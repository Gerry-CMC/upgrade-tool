"""§28 GUI 布局 —— 多页签 + 取消顶部操作条 + 主机清单默认选中（V1.1 排版调整）。

V1.1 把界面从"顶部操作条 + 五个页签"改成"**只有页签**"：

* 配置 / 主机清单 / 固件仓库三个路径框从第一行收进「升级配置」页里一个
  **默认折叠**的「工作路径」组；
* 动作按钮按"准备清单 → 准备固件 → 传送文件 → 扫描刷写"四步分组，落在向导页；
  （V1.5：传送独立成第 3 步，扫描与升级顺延为第 4 步；**没有菜单栏**，
  「高级（改仓库结构 / 开发者工具）」整组不显示；
  不指定产品型号时扫描**全部**设备类型，不再拦住用户）
* 主机清单**默认选中**（有默认值，日常不用选路径），内容改走「编辑主机清单」/
  「上传 Excel」；
* 同一动作在多个页签各有一个入口，**可用性必须同步**。

这几条都是"改回去也照样能跑"的结构性约定，只有钉住断言才守得住，故单独成文件。

**为什么窗口断言跑在子进程里**：构造 ``MainWindow`` 会拉起 Qt，而无头 Linux 上
``QFontDatabase`` 在部分发行版会让解释器直接 abort（不是异常，``try`` 捕不到，
实测会让整个 pytest 以 127 退出）。放进子进程后，Qt 崩了最多是本用例失败或跳过，
不会把整个测试进程带走。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.failure_scenario


@pytest.fixture(autouse=True)
def _gui_points_at_seeded_repo(
    firmware_repo_with_version: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """让本文件里直接构造的 ``MainWindow()`` 指向自带固件的临时仓库。

    ``_seed_reboot_row`` 依赖"表格里至少有一行带已入库版本的产品"；仓库里的真实
    ``firmware/**/manifest.yaml`` 可能被清理，故用测试自足的仓库替代，避免断言
    绑在仓库当前有没有示例固件上（见 conftest 的"测试自足"原则）。
    """
    monkeypatch.setattr("gui.build._DEFAULT_FIRMWARE", str(firmware_repo_with_version))


pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

# 无头 Linux（CI / 沙箱）没有 DISPLAY，强制 offscreen 避免 Qt abort；
# 带显示的机器保持原平台，行为不变（几何断言与平台无关）。
if sys.platform == "linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_ROOT = Path(__file__).resolve().parent.parent

#: 子进程里打印结果的哨兵（前面可能有 Qt 的杂音，不能只靠最后一行）。
_MARK = "<<<GUI_LAYOUT>>>"

#: Qt 起不来时 stderr 里的特征串 —— 这些情况跳过而不是判失败
#: （缺 Qt 系统库/无显示环境是环境问题，不是这段代码的问题）。
_QT_ABORT_HINTS = (
    "could not load the Qt platform plugin",
    "could not connect to display",
    "xcb",
    "Aborted",
    "This application failed to start",
)


def _inspect_window() -> dict:
    """在子进程里构造 MainWindow 并返回结构快照（Qt 崩了也不会带走 pytest）。"""
    script = f'''
import json, os, sys
sys.path.insert(0, {str(_ROOT)!r})
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QGroupBox, QHBoxLayout, QPushButton, QSizePolicy
app = QApplication([])
from gui.main import MainWindow, _ROLE_DEVICE_ID

w = MainWindow()
central = w.centralWidget()

# 三个路径框的祖先链上第一个 QGroupBox 是谁 —— 用来证明它们已经不在第一行，
# 而是被收进了「工作路径」组。
def ancestor_group(widget):
    node = widget.parent()
    while node is not None:
        if isinstance(node, QGroupBox):
            return node.title()
        node = node.parent()
    return ""

w._set_action_enabled("scan", False)
scan_disabled = [b.isEnabled() for b in w._action_buttons.get("scan", [])]
w._set_action_enabled("scan", True)
scan_restored = [b.isEnabled() for b in w._action_buttons.get("scan", [])]

# ---- 设备表：扫描行 vs 计划行 ----
def row_of(table, index):
    return [table.item(index, c).text() if table.item(index, c) else "" for c in range(table.columnCount())]

# 动作列**按表头名反查**（列号会随表头调整而漂，写死 8 就会测错列）
_headers = [w.devices_table.horizontalHeaderItem(c).text() for c in range(w.devices_table.columnCount())]
ACTION_COL = _headers.index("动作")

# 「机器 IP」列的数据来自清单（MainWindow._host_labels），子进程里直接种一个
w._host_labels = {{"srv-a": "10.0.0.5"}}

w._fill_device_table([{{
    "host_id": "srv-a", "device_id": "d-0000_3b_00_0", "pci_address": "0000:3b:00.0",
    "controller_alias": "c0", "device_type": "raid", "vendor": "broadcom",
    "model": "9560-16i", "firmware_version": "7.20", "planned": False,
}}])
scan_row = row_of(w.devices_table, 0)
scan_action_widget = type(w.devices_table.cellWidget(0, ACTION_COL)).__name__
scan_estimate = scan_row[_headers.index("预估耗时")]
# device_id 不再占列，但「保存计划」还得靠它定位条目 —— 断言它挂在单元格数据位上
scan_device_id_role = w.devices_table.item(0, _headers.index("机器 IP")).data(_ROLE_DEVICE_ID)

w._fill_device_table([{{
    "host_id": "srv-a", "device_id": "d-0000_3b_00_0", "pci_address": "0000:3b:00.0",
    "controller_alias": "c0", "device_type": "raid", "vendor": "broadcom",
    "model": "9560-16i", "current_version": "7.20", "target_version": "7.21",
    "action": "UPGRADE", "risk_level": "high", "rollback_path": "REPO_IMAGE",
    "reason": "", "planned": True,
}}])
plan_row = row_of(w.devices_table, 0)
plan_action_widget = type(w.devices_table.cellWidget(0, ACTION_COL)).__name__
plan_action_data = w.devices_table.cellWidget(0, ACTION_COL).currentData()
# 动作列的**单元格文本恒为空**（留空是为了不让 "—" 从透明的下拉/标签背后透出来，
# 见 `_fill_device_table` 的注释），所以"显示中文"只能读控件自己的文本。
plan_action_text = w.devices_table.cellWidget(0, ACTION_COL).currentText()

wizard_buttons = [b.text() for b in w.findChildren(QPushButton)]

# ---- V1.5：路径全自动识别，界面上**没有**「工作路径」开关 ----
paths_hidden_default = w.paths_group.isHidden()
paths_toggle_present = hasattr(w, "paths_toggle")
workspace_hint = w.workspace_label.text()
workspace_tip = w.workspace_label.toolTip()

# ---- 第 2 步：常显（不再可折叠），产品表吃掉剩余高度 ----
step2_collapsible = w.firmware_group.isCheckable()
step2_table_expanding = (
    w.firmware_table.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Expanding
)
step2_table_max_height = w.firmware_table.maximumHeight()
step2_title = w.firmware_group.title()

# ---- V1.5：没有菜单栏（文件/工具/视图/帮助整条撤掉），高级区不在界面上 ----
from PySide6.QtWidgets import QMenu

menu_count = len(w.findChildren(QMenu))
advanced_present = hasattr(w, "advanced_group")
shortcuts = sorted({{a.shortcut().toString() for a in w.actions() if a.shortcut()}})

# ---- 第 2 步：产品型号多选 + 版本下拉 ----
product_items = w.products_combo.items()
w.products_combo.set_selected([item[0] for item in product_items[:2]])
firmware_rows = w.firmware_table.rowCount()
firmware_headers = [
    w.firmware_table.horizontalHeaderItem(c).text()
    for c in range(w.firmware_table.columnCount())
]
version_col = firmware_headers.index("目标版本")
version_widget = (
    type(w.firmware_table.cellWidget(0, version_col)).__name__ if firmware_rows else "None"
)
version_options = (
    [
        w.firmware_table.cellWidget(0, version_col).itemText(i)
        for i in range(w.firmware_table.cellWidget(0, version_col).count())
    ]
    if firmware_rows
    else []
)
selected_versions = dict(w._selected_versions)
# 哪些产品**在仓库里真有已入库版本** —— 现场会删掉不再需要的固件，
# 断言不能假设"配置表里的每个型号都一定有版本"（那是环境耦合）。
from pathlib import Path
from firmware_manager.catalog import versions_of
_fw_root = Path(w.firmware_edit.text())
products_with_versions = [
    key
    for key, _label in product_items
    if w._catalog is not None
    and w._catalog.get(key) is not None
    and versions_of(_fw_root, w._catalog.get(key))
]

# ---- V1.5：不指定产品型号 = 扫描全部设备类型 ----
_rows_all = [
    {{"vendor": "broadcom", "model": "9560-16i", "device_type": "raid"}},
    {{"vendor": "intel", "model": "x710", "device_type": "nic"}},
]
w.products_combo.clear_selection()
scan_all_rows = len(w._filter_devices(_rows_all))
# 收窄效果拿"配置表里确实存在的那一款"来比：拿任意一款可能两行都命中不了
_prod = w._catalog.find_device_product(vendor="broadcom", model="9560-16i") if w._catalog else None
if _prod is not None:
    w.products_combo.set_selected([_prod.key])
    _kept = w._filter_devices(_rows_all)
    scan_scoped_rows = len(_kept)
    scan_scoped_vendor = _kept[0].get("vendor") if _kept else ""
else:  # pragma: no cover - 配置表为空时不比较收窄效果
    scan_scoped_rows = -1
    scan_scoped_vendor = ""
# 还原上面的多选（后续 payload 仍按"选中前两款"来算）
w.products_combo.set_selected([item[0] for item in product_items[:2]])

# ---- 日志页：按主机 / IP 归类 ----
log_host_items = [w.log_host_combo.itemText(i) for i in range(w.log_host_combo.count())]
log_source_items = [w.log_source_combo.itemText(i) for i in range(w.log_source_combo.count())]

# ---- 分组框归属：参数设置必须在第 1 步 ----
def owner_group(button):
    node = button.parent()
    while node is not None:
        if isinstance(node, QGroupBox):
            return node.title()
        node = node.parent()
    return ""

settings_owner = ""
for b in w.findChildren(QPushButton):
    if b.text() == "参数设置":
        settings_owner = owner_group(b)
        break
capacity_owner = ""
for b in w.findChildren(QPushButton):
    if b.text() == "批量能力预检":
        capacity_owner = owner_group(b)
        break
distribute_owner = ""
for b in w.findChildren(QPushButton):
    if "固件及工具传送" in b.text():
        distribute_owner = owner_group(b)
        break

# 第 3 步里主线四步按钮的**横向顺序**。按钮不是 QGroupBox 的直接子控件 ——
# 中间还夹着一层承接 QHBoxLayout 的 QWidget，而那一层又在 QTabWidget 的页里，
# 所以只能按 QHBoxLayout 全量找（按 item.widget() 下钻会在页签边界断掉）。
def _main_line_buttons(box):
    order = []
    for i in range(box.count()):
        item = box.itemAt(i)
        widget = item.widget() if item is not None else None
        if isinstance(widget, QPushButton) and widget.text().startswith(("①", "②", "③", "④")):
            order.append(widget.text())
    return order


step_three_button_order = []
for _box in w.findChildren(QHBoxLayout):
    _texts = _main_line_buttons(_box)
    if len(_texts) >= 4:
        step_three_button_order = _texts
        break

# ---- 排障入口：设备页「导出原始输出…」默认不可用（还没扫过，没有东西可导）----
export_raw_present = hasattr(w, "export_raw_button")
export_raw_enabled_before_scan = w.export_raw_button.isEnabled() if export_raw_present else None
export_raw_text = w.export_raw_button.text() if export_raw_present else ""

payload = {{
    "export_raw_present": export_raw_present,
    "export_raw_enabled_before_scan": export_raw_enabled_before_scan,
    "export_raw_text": export_raw_text,
    "wizard_buttons": wizard_buttons,
    "device_headers": [w.devices_table.horizontalHeaderItem(c).text() for c in range(w.devices_table.columnCount())],
    "host_headers": [
        w.hosts_table.horizontalHeaderItem(c).text() for c in range(w.hosts_table.columnCount())
    ],
    "scan_row": scan_row,
    "scan_device_id_role": scan_device_id_role,
    "scan_action_widget": scan_action_widget,
    "plan_row": plan_row,
    "plan_action_widget": plan_action_widget,
    "plan_action_data": plan_action_data,
    "plan_action_text": plan_action_text,
    "has_view_products_button": any("查看产品型号与固件" in text for text in wizard_buttons),
    "has_legacy_manage_button": any("查看 / 修改已有" in text for text in wizard_buttons),
    "has_edit_firmware_button": any("修改 / 删除已有固件" in text for text in wizard_buttons),
    "has_new_vendor_button": any("新增厂商" in text for text in wizard_buttons),
    "has_params_button": any(text == "参数设置" for text in wizard_buttons),
    "has_one_click_button": any("一键升级" in text for text in wizard_buttons),
    "has_legacy_one_click_button": any("一条龙" in text for text in wizard_buttons),
    "has_distribute_button": any("固件及工具传送" in text for text in wizard_buttons),
    "has_tool_library_button": any(
        ("主控工具库" in text or "上传升级工具" in text) for text in wizard_buttons
    ),
    "distribute_dir_hint": w.distribute_dir_label.text(),
    "one_click_text": next((t for t in wizard_buttons if "一键升级" in t), ""),
    "step_three_button_order": step_three_button_order,
    "has_distribute_before_flash_toggle": hasattr(w, "distribute_before_flash"),
    "paths_hidden_default": paths_hidden_default,
    "paths_toggle_present": paths_toggle_present,
    "workspace_hint": workspace_hint,
    "workspace_tip": workspace_tip,
    "step2_collapsible": step2_collapsible,
    "step2_table_expanding": step2_table_expanding,
    "step2_table_max_height": step2_table_max_height,
    "step2_title": step2_title,
    "menu_count": menu_count,
    "advanced_present": advanced_present,
    "shortcuts": shortcuts,
    "scan_all_rows": scan_all_rows,
    "scan_scoped_rows": scan_scoped_rows,
    "scan_scoped_vendor": scan_scoped_vendor,
    "distribute_owner_group": distribute_owner,
    "settings_owner_group": settings_owner,
    "capacity_owner_group": capacity_owner,
    "capacity_button_in_window": any(text == "批量能力预检" for text in wizard_buttons),
    "product_items": [item[1] for item in product_items],
    "product_selected": list(w.products_combo.selected_keys()),
    "firmware_rows": firmware_rows,
    "firmware_headers": firmware_headers,
    "version_widget": version_widget,
    "version_options": version_options,
    "selected_versions": selected_versions,
    "products_with_versions": products_with_versions,
    "scan_estimate": scan_estimate,
    "log_host_items": log_host_items,
    "log_source_items": log_source_items,
    "log_buckets": sorted(w._log_buckets.keys()),
    "tabs": [w.tabs.tabText(i) for i in range(w.tabs.count())],
    "current_tab": w.tabs.tabText(w.tabs.currentIndex()),
    "central_widgets": central.layout().count(),
    "settings": w.settings_edit.text(),
    "inventory": w.inventory_edit.text(),
    "firmware": w.firmware_edit.text(),
    "settings_group": ancestor_group(w.settings_edit),
    "inventory_group": ancestor_group(w.inventory_edit),
    "paths_collapsed": w.paths_body.isHidden(),
    "paths_collapsible": w.paths_group.isCheckable(),
    "action_groups": {{k: len(v) for k, v in w._action_buttons.items()}},
    "scan_disabled": scan_disabled,
    "scan_restored": scan_restored,
    "scan_default": w.scan_button.isEnabled(),
    "upgrade_default": w.upgrade_button.isEnabled(),
    "cancel_default": w.cancel_button.isEnabled(),
}}
print("{_MARK}" + json.dumps(payload))
'''
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=180,
        check=False,
    )
    for line in (completed.stdout or "").splitlines():
        if line.startswith(_MARK):
            return json.loads(line[len(_MARK) :])
    blob = f"{completed.stdout}\n{completed.stderr}"
    if any(hint.lower() in blob.lower() for hint in _QT_ABORT_HINTS):
        pytest.skip(f"当前环境起不了 Qt（{completed.returncode}）：{blob.strip()[:400]}")
    raise AssertionError(
        f"子进程没能给出布局快照（退出码 {completed.returncode}）：\n{blob[:2000]}"
    )


@pytest.fixture(scope="module")
def layout() -> dict:
    return _inspect_window()


# ---------------------------------------------------------------------- #
# 默认路径解析（纯函数，不碰 Qt）
# ---------------------------------------------------------------------- #
def test_default_path_prefers_existing_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """默认路径要挑**真实存在**的那一份，而不是无脑拼字符串。"""
    from gui.main import resolve_default_path

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text("execution: {}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert resolve_default_path("config/settings.yaml") == tmp_path / "config" / "settings.yaml"


def test_default_path_falls_back_to_relative(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """候选都不存在时返回相对路径（界面要能显示"它打算去哪儿找"，不能是空串）。"""
    from gui.main import resolve_default_path

    monkeypatch.chdir(tmp_path)

    resolved = resolve_default_path("definitely/not/here.yaml")

    assert resolved == Path("definitely/not/here.yaml")
    assert not resolved.is_absolute()


def test_project_roots_are_deduplicated() -> None:
    """候选根目录去重：同一目录出现两次会让"按序尝试"变成"试两遍"。"""
    from gui.main import _project_roots

    roots = _project_roots()

    assert len(roots) == len(set(roots))
    assert _ROOT in roots


def test_app_icon_path_follows_the_packaged_layouts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """图标要按"程序真实位置"找 —— 冻结后**主模块**的 ``__file__`` 是 exe 路径。

    回归（2026-10-28）：源码运行正常，打包版窗口/任务栏图标静默退回 Qt 默认占位图
    （旧实现只认 PyInstaller 的 ``sys._MEIPASS``，Nuitka 下退到
    ``Path(__file__).parent / "resources"`` = ``_app/resources``，而图标实际在
    ``_app/gui/resources``）。
    """
    from gui import app_icon, presentation

    def _plant(base: Path) -> Path:
        icon = base / "gui" / "resources" / "app.ico"
        icon.parent.mkdir(parents=True)
        icon.write_bytes(b"\x00")
        return icon

    # ① Nuitka 独立产物：exe 与随包数据同级（_app/）
    app_dir = tmp_path / "_app"
    app_dir.mkdir()
    nuitka_icon = _plant(app_dir)
    monkeypatch.setattr(sys, "executable", str(app_dir / "FirmwareManager_v0.1.0.exe"))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert app_icon.app_icon_path() == nuitka_icon

    # ② PyInstaller：数据收进 _MEIPASS（_internal/），exe 在它上一级
    internal = tmp_path / "packaged" / "_internal"
    internal.mkdir(parents=True)
    exe = tmp_path / "packaged" / "FirmwareManager_v0.1.0.exe"
    exe.write_bytes(b"\x00")
    frozen_icon = _plant(internal)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(internal), raising=False)
    assert app_icon.app_icon_path() == frozen_icon

    # ③ 哪儿都没有 → None（不阻断启动，退回 Qt 默认图）
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(sys, "executable", str(empty / "FirmwareManager.exe"))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.chdir(empty)
    monkeypatch.setattr(presentation, "_project_roots", lambda: ())
    assert app_icon.app_icon_path() is None


def test_pin_taskbar_identity_round_trips_on_windows() -> None:
    """任务栏身份要真的设进进程、并且读得回来（2026-10-28"任务栏默认方块"的修法）。

    ``SetCurrentProcessExplicitAppUserModelID`` 是 Windows 给进程发身份证的唯一入口；
    这里验的是"调用真的生效"，而不是"我们调了它" —— 它不生效就还是默认方块。
    """
    from gui import app_icon

    if sys.platform != "win32":
        assert app_icon.pin_taskbar_identity() is False
        return

    assert app_icon.pin_taskbar_identity() is True

    import ctypes

    shell32 = ctypes.windll.shell32
    buf = ctypes.c_wchar_p()
    assert shell32.GetCurrentProcessExplicitAppUserModelID(ctypes.byref(buf)) == 0
    assert buf.value == app_icon.APP_USER_MODEL_ID
    ole32 = ctypes.windll.ole32
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree(ctypes.cast(buf, ctypes.c_void_p))


def test_app_icon_refuses_a_file_it_cannot_decode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """文件"在"不等于图标可用：``QIcon`` 是惰性的，坏文件会一路静默到方块。

    回归（2026-10-30）：``app_icon()`` 原先只查"文件在不在"。一个损坏的 / Qt 解不开的
    ``app.ico`` 会原样返回，``app.setWindowIcon()`` 收到 null 图标后显示 Qt 默认方块 ——
    与"文件根本不在"外观完全一样，却半句提示都没有（交付形态是窗口化产物，
    ``sys.stderr`` 是 ``None``，连 stderr 那半句也到不了人眼）。
    """
    from PySide6.QtWidgets import QApplication

    from gui import app_icon as icon_module

    # QIcon 解码要有 QGuiApplication（没有它 Qt 会直接 qFatal），本模块的 GUI 用例
    # 都在子进程里建 app，所以这里得自己建一个。
    QApplication.instance() or QApplication([])

    def _plant(payload: bytes) -> None:
        base = tmp_path / "_app"
        icon = base / "gui" / "resources" / "app.ico"
        icon.parent.mkdir(parents=True, exist_ok=True)
        icon.write_bytes(payload)
        monkeypatch.setattr(sys, "executable", str(base / "FirmwareManager_v0.1.0.exe"))
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    # 坏文件：路径解析得到，Qt 却一个尺寸都解不出来
    _plant(b"this is not an ICO")
    assert icon_module.app_icon() is None
    problem = icon_module.last_problem()
    assert problem is not None, "读不出来的图标必须留下原因，否则现场只看到方块"
    assert icon_module.APP_ICON_RELATIVE in problem

    # 换成真图标后必须恢复，并且**清掉**上一次的原因（否则会一直误报）
    _plant((_ROOT / "gui" / "resources" / "app.ico").read_bytes())
    assert icon_module.app_icon() is not None
    assert icon_module.last_problem() is None


def test_new_vendor_script_is_unreachable_in_a_packaged_layout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """「新增厂商 Adapter」只在源码环境可用：打包产物里必须解析不出脚本。

    ``tools/new_vendor.py`` 是源码工具（不随包），而且冻结后 ``sys.executable`` 是 exe
    本身、不是 Python 解释器。旧实现按 ``Path(__file__).parent.parent / "tools"`` 拼路径，
    主模块的 ``__file__`` 是 exe 时这会算到交付目录之外 —— 用户点"确定"只能等到
    subprocess 抛"系统找不到指定的文件"（2026-10-28 修）。
    """
    from gui import main as gui_main

    # 源码环境：能找到（cwd 或源码根命中）
    monkeypatch.chdir(_ROOT)
    assert gui_main._new_vendor_script_path() == _ROOT / "tools" / "new_vendor.py"

    # 打包布局：源码根就是 _app/，那里没有 tools/ → 明确返回 None（由调用方给出说明）
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gui_main, "_project_roots", lambda: (tmp_path,))
    assert gui_main._new_vendor_script_path() is None


# ---------------------------------------------------------------------- #
# 窗口结构（子进程）
# ---------------------------------------------------------------------- #
def test_tabs_replace_the_top_toolbar(layout: dict) -> None:
    """整窗只剩「页签 + 进度条」两件东西，顶部操作条已被移除。

    V1.5 在原 6 个页签后追加了『任务执行』（参照 PRD §22 示意图风格的可视化面板），
    其余 6 个页签保持原样、入口不变。
    """
    assert layout["central_widgets"] == 2
    assert layout["tabs"] == [
        "升级配置",
        "Dashboard",
        "主机",
        "设备",
        "升级 Job",
        "任务执行",
        "驱动",
        "日志",
    ]


def test_wizard_is_the_default_tab(layout: dict) -> None:
    """向导页是默认页签 —— 小白打开就该看到"从哪开始"。"""
    assert layout["current_tab"] == "升级配置"


def test_paths_live_in_a_collapsed_wizard_group(layout: dict) -> None:
    """三个路径框搬进「工作路径」组，且**默认折叠**（不再占第一行）。"""
    for key in ("settings_group", "inventory_group"):
        assert layout[key].startswith("工作路径"), layout[key]
    assert layout["paths_collapsible"] is True
    assert layout["paths_collapsed"] is True


def test_paths_are_auto_detected_so_no_picker_is_offered(layout: dict) -> None:
    """V1.5：三个路径**全自动识别**，界面上不再有「工作路径」开关。

    默认值跟着工具自己的位置算（当前目录 → 安装目录），整包拷到哪台机器就
    跟到哪儿。给一个"改路径"的入口只会让人怀疑"我是不是该先填点什么"。
    但"当前用的是哪套工作区"必须看得见 —— 排障时第一个要确认的就是它。
    """
    assert layout["paths_toggle_present"] is False
    assert layout["paths_hidden_default"] is True
    assert "工作区" in layout["workspace_hint"], layout["workspace_hint"]
    # 三个路径在悬浮提示里都能查到（不显示 ≠ 查不到）
    for name in ("配置文件", "主机清单", "固件仓库"):
        assert name in layout["workspace_tip"], layout["workspace_tip"]


def test_step2_is_always_visible_and_table_fills_page(layout: dict) -> None:
    """第 2 步「选择产品与固件」**不再可折叠**：整组常显，产品表吃掉剩余高度。

    折叠的唯一好处是"先不看这一段"，但收起后多出来的高度只能变成第 3 步下面
    一大块空白；而产品表恰恰是本页唯一随选择变长的控件。故取消勾选框，
    并把表格的纵向策略改成 Expanding、去掉 210px 的高度上限。
    """
    assert layout["step2_collapsible"] is False
    assert layout["step2_table_expanding"] is True
    # 没有上限（QWidget 默认上限远大于任何屏幕高度），否则填不满底部空白
    assert layout["step2_table_max_height"] > 10000
    # 标题仍带选择摘要：滚到第 3 步时也看得出这轮选了哪几款
    assert "尚未选择产品型号" in layout["step2_title"]


def test_advanced_entries_are_not_shown_at_all(layout: dict) -> None:
    """V1.5：「高级（改仓库结构 / 开发者工具）」**整组不显示**。

    以前是"收起的折叠区"，但折叠区本身就是诱惑 —— 现场刷机的手会去点它，
    而里面的动作（改 manifest / 删包 / 搬目录）一旦漏刷索引就会让整仓固件
    拒绝加载（§10.2）。真正需要的人走命令行 fwmanager。
    """
    assert layout["advanced_present"] is False
    for gone in ("手工新建固件", "编辑产品型号配置表", "修改 / 删除已有固件", "新增厂商"):
        assert not any(gone in text for text in layout["wizard_buttons"]), gone


def test_there_is_no_menu_bar(layout: dict) -> None:
    """V1.5：首行的 文件 / 工具 / 视图 / 帮助 整条菜单栏撤掉。

    菜单里列的是与页面按钮**同一批**动作，只是换个名字（"参数设置"在菜单里
    可能叫"工具"），对小白来说多一层"我该看哪里"。撤掉后快捷键仍然保留 ——
    动作挂在窗口上，不显示但可触发（见 :meth:`MainWindow._build_actions`）。
    """
    assert layout["menu_count"] == 0, layout["menu_count"]
    # 快捷键不能跟着菜单一起消失（Ctrl+1..7 切页签、Ctrl+R 刷新、F1 关于）
    for key in ("Ctrl+R", "Ctrl+1", "Ctrl+7", "F1"):
        assert key in layout["shortcuts"], layout["shortcuts"]


def test_inventory_is_selected_by_default(layout: dict) -> None:
    """主机清单**默认选中**：不填也能直接开干，改内容走 Excel / 表格编辑。"""
    for key in ("settings", "inventory", "firmware"):
        assert layout[key].strip(), f"{key} 路径为空"
    assert Path(layout["inventory"]).name == "hosts.yaml"
    assert Path(layout["firmware"]).name == "firmware"


def test_flow_actions_have_entries_in_their_own_tabs(layout: dict) -> None:
    """扫描/计划/执行/取消在向导页之外还有"就地入口"，故每个键至少两个按钮。"""
    for key in ("scan", "plan", "upgrade", "cancel"):
        assert layout["action_groups"].get(key, 0) >= 2, key


def test_action_buttons_stay_in_sync(layout: dict) -> None:
    """同名动作的多个按钮**同开同关**，否则会出现"这页能点、那页灰着"。"""
    assert layout["scan_disabled"] and not any(layout["scan_disabled"])
    assert all(layout["scan_restored"])


def test_initial_enabled_state_matches_prd_flow(layout: dict) -> None:
    """执行升级必须**先生成计划**才能点；取消只在跑起来之后才可用。"""
    assert layout["scan_default"] is True
    assert layout["upgrade_default"] is False
    assert layout["cancel_default"] is False


# ---------------------------------------------------------------------- #
# 设备表 / 主机表的列（§"发现的设备信息从哪里来"）
# ---------------------------------------------------------------------- #
def test_device_table_shows_hardware_identity_after_scan(layout: dict) -> None:
    """扫描行必须自带"能认出这是哪张卡"的信息，而不是一排空格。"""
    headers = layout["device_headers"]
    for name in ("类型", "厂商 / 型号", "当前版本", "目标版本"):
        assert name in headers, headers

    row = layout["scan_row"]
    assert row[headers.index("机器 IP")] == "10.0.0.5"
    assert row[headers.index("BDF")] == "0000:3b:00.0"
    assert row[headers.index("类型")] == "RAID"
    # 厂商与型号用空格相接（现场念法「Linkdata 2230-18i」），不再用 " / "。
    assert row[headers.index("厂商 / 型号")] == "broadcom 9560-16i"
    # 当前版本取自扫描快照；目标版本要等计划
    assert row[headers.index("当前版本")] == "7.20"
    assert row[headers.index("目标版本")] == "—"


def test_device_table_drops_internal_and_drifting_columns(layout: dict) -> None:
    """``设备 ID`` 与 ``c#`` 两列不再出现（一个对使用者无意义，一个会漂移）。

    device_id 不能就这么丢掉 —— 「保存计划」按它对回条目 —— 所以它挂在单元格
    的数据位上，而不是占一列。
    """
    headers = layout["device_headers"]
    assert "设备 ID" not in headers, headers
    assert "c#" not in headers, headers
    assert "机器 IP" in headers, headers
    assert layout["scan_device_id_role"] == "d-0000_3b_00_0"


def test_device_page_offers_a_raw_output_export(layout: dict) -> None:
    """某一列（BDF / 型号 / 版本）显示得不对时，必须有"把厂商工具原始输出拿出来"的入口。

    没扫过时按钮应禁用 —— 灰着比"点了导出一个空文件"更能说明前置条件。
    """
    assert layout["export_raw_present"] is True
    assert "原始输出" in layout["export_raw_text"], layout["export_raw_text"]
    assert layout["export_raw_enabled_before_scan"] is False


def test_unplanned_rows_say_so_instead_of_being_blank(layout: dict) -> None:
    """没生成计划时动作列写「待生成计划」，并且**不给下拉**——
    给了下拉就等于暗示"现在改的动作会生效"。

    有计划时给下拉：**显示中文、携带英文**（现场只看中文，回写计划用 ``itemData``）。

    ⚠️ "显示中文"读的是**下拉控件自己的文本**，不是单元格 item 的文本 ——
    动作列的 item 被**刻意留空**（``_fill_device_table``：QLabel 背景透明，
    留着 "—" 会从控件背后透出来造成重叠）。断言 item 文本会恒为 ``""``。
    """
    assert layout["scan_action_widget"] == "QLabel"

    headers = layout["device_headers"]
    assert layout["plan_action_widget"] == "QComboBox"
    assert layout["plan_row"][headers.index("目标版本")] == "7.21"
    assert layout["plan_action_text"] == "升级"
    assert layout["plan_action_data"] == "UPGRADE"


def test_host_table_has_a_recognized_device_type_column(layout: dict) -> None:
    """主机页要能看出"这台机器上识别到了哪几类卡"。"""
    assert "识别到的设备类型" in layout["host_headers"]


def test_host_table_splits_ssh_state_from_discovery_outcome(layout: dict) -> None:
    """「SSH 状态」与「发现结果」必须是两列。

    以前只有一列，内容写成 ``可达（主机 srv-002 全部 Adapter 发现失败：…）`` ——
    同一格里既说"连上了"又说"什么都没发现"，用户既不知道该修网络还是该传工具，
    长文本还会把整列撑爆。拆开之后：SSH 状态只回答连没连上，发现结果只回答
    连上之后认出了什么。
    """
    assert "SSH 状态" in layout["host_headers"]
    assert "发现结果" in layout["host_headers"]
    assert layout["host_headers"].index("SSH 状态") < layout["host_headers"].index("发现结果")


def test_scan_failure_verdict_separates_unreachable_from_missing_tools() -> None:
    """纯函数：把扫描失败明细翻译成两个单元格文本（不需要 Qt，直接测）。

    这条是"该修网络"与"该传工具"的分水岭 —— 两者在旧界面上长得一模一样。
    """
    from gui.main import _scan_failure_verdict

    unreachable = _scan_failure_verdict(
        {"error_code": "AUTH_FAILED", "adapter_error_codes": ["AUTH_FAILED"]}
    )
    assert unreachable[0] == "不可达"

    no_tool = _scan_failure_verdict(
        {
            "error_code": "DEVICE_NOT_FOUND",
            "adapter_error_codes": ["TOOL_MISSING", "TOOL_MISSING"],
        }
    )
    assert no_tool[0] == "可达"
    assert "固件及工具传送" in no_tool[1], no_tool

    partial = _scan_failure_verdict(
        {
            "error_code": "DEVICE_NOT_FOUND",
            "adapter_error_codes": ["TOOL_MISSING", "COMMAND_FAILED"],
        }
    )
    assert partial[0] == "可达"
    assert "部分" in partial[1], partial

    empty = _scan_failure_verdict({"error_code": "", "adapter_error_codes": []})
    assert empty[0] == "可达"
    assert "没认出" in empty[1], empty


def test_scan_failure_verdict_tells_no_hardware_apart_from_missing_tools() -> None:
    """SSH 通、机器上**任何受支持的设备都没有**（虚机 / 未插卡）—— 不能叫用户去传工具。

    引擎在"SSH 与 lspci 都跑通、但一个候选设备都没有（覆盖全部类型）"时给出
    ``diagnosis=no_supported_hardware``。这一类与"缺厂商工具"的下一步动作完全相反：
    前者传了工具也依然什么都没有，后者传完就能认出来。
    """
    from gui.main import _scan_failure_verdict

    no_hardware = _scan_failure_verdict(
        {
            "error_code": "DEVICE_NOT_FOUND",
            "adapter_error_codes": ["TOOL_MISSING", "TOOL_MISSING", "TOOL_MISSING"],
            "diagnosis": "no_supported_hardware",
        }
    )

    assert no_hardware[0] == "可达"
    assert "没有任何受支持的设备" in no_hardware[1], no_hardware
    assert "传送" not in no_hardware[1], "不该让人去传工具"


def test_scan_failure_verdict_tells_type_mismatch_apart_from_no_hardware() -> None:
    """机器上**有卡**、只是不属于本次所选类型（第 2 步选了别的型号）—— 不能误报"没设备"。

    引擎在"lspci 探到了候选设备、但被类型收窄过滤光"时给出 ``diagnosis=type_mismatch``。
    下一步是改选 / 清空产品型号后重扫，而不是断定没有卡、也不是去传工具。
    """
    from gui.main import _scan_failure_verdict

    mismatch = _scan_failure_verdict(
        {
            "error_code": "DEVICE_NOT_FOUND",
            "adapter_error_codes": ["DEVICE_NOT_FOUND"],
            "diagnosis": "type_mismatch",
        }
    )

    assert mismatch[0] == "可达"
    assert "有卡" in mismatch[1], mismatch
    assert "产品型号" in mismatch[1], "应引导改选/清空产品型号"
    assert "传送" not in mismatch[1], "不该让人去传工具"


def test_scan_failure_verdict_still_says_missing_tool_without_that_diagnosis() -> None:
    """没有诊断字段时保持原判据（老调用方 / 引擎异常路径都不该改行为）。"""
    from gui.main import _scan_failure_verdict

    verdict = _scan_failure_verdict(
        {"error_code": "DEVICE_NOT_FOUND", "adapter_error_codes": ["TOOL_MISSING"]}
    )

    assert "固件及工具传送" in verdict[1], verdict


def test_wizard_offers_a_read_only_view_of_products_and_firmware(layout: dict) -> None:
    """第 2 步的主入口是**只读**查看（V1.3 需求 3：用户只需要看，不需要改）。"""
    assert layout["has_view_products_button"] is True
    # 旧的"查看 / 修改已有固件"不出现在界面上（V1.5：改仓库的入口全部隐藏）
    assert layout["has_legacy_manage_button"] is False
    assert layout["has_edit_firmware_button"] is False


# ---------------------------------------------------------------------- #
# 展示层小工具（纯函数）
# ---------------------------------------------------------------------- #
def test_format_kinds_renders_counts() -> None:
    from gui.main import _format_kinds

    assert _format_kinds({}) == "—"
    assert _format_kinds({"RAID": 2, "NIC": 1}) == "NIC×1，RAID×2"


def test_cell_or_dash_never_renders_blank() -> None:
    from gui.main import _cell_or_dash

    assert _cell_or_dash("") == "—"
    assert _cell_or_dash(None) == "—"
    assert _cell_or_dash("  ") == "—"
    assert _cell_or_dash("7.20") == "7.20"


# ---------------------------------------------------------------------- #
# V1.2 交互调整（选产品型号 → 扫描 / 计划 / 升级只处理选中产品）
# ---------------------------------------------------------------------- #
def test_step2_offers_a_multi_select_product_picker(layout: dict) -> None:
    """第 2 步的「产品型号」必须是**可多选的下拉**，选项来自产品型号配置表。

    单选下拉不够用：现场一次通常要升两种卡（如 RAID + HBA），
    单选会逼着用户刷两轮，而两轮之间目标机的状态已经变了。
    """
    assert layout["product_items"], "产品型号下拉是空的（配置表没加载？）"
    assert layout["product_selected"], "多选后 selection_changed 没有回传选择集"
    for label in layout["product_items"]:
        assert "（" in label and "）" in label, label


def test_step2_shows_a_version_dropdown_per_product(layout: dict) -> None:
    """每个选中产品一行，目标版本列是**下拉**（上传固件后这里会出现新版本）。

    ⚠ 不假设"每个产品都一定已有入库版本"：现场会删掉不再需要的固件，
    仓库里没有该型号的版本目录时，那一行的下拉本来就是空的。
    这里只要求"有版本的型号必须被默认选中"。
    """
    assert layout["firmware_rows"] == len(layout["product_selected"])
    assert layout["version_widget"] == "QComboBox"
    assert layout["version_options"], "版本下拉没有列出已入库版本"
    for key in layout["product_selected"]:
        if key in layout["products_with_versions"]:
            assert layout["selected_versions"].get(key), key


def test_step2_offers_a_target_version_and_no_rollback_column(layout: dict) -> None:
    """需求 6（V1.19 起）：第 2 步只有「目标版本」下拉 + 「机器是否重启」。

    回滚功能已停用（2026-09-29）：第 2 步不再有「回滚版本」列。
    """
    assert "目标版本" in layout["firmware_headers"]
    assert "回滚版本" not in layout["firmware_headers"]
    assert "机器是否重启" in layout["firmware_headers"]
    assert layout["version_widget"] == "QComboBox"


def test_new_vendor_entry_is_not_shown(layout: dict) -> None:
    """「新增厂商 Adapter（代码骨架）」是开发者动作，界面上不提供入口。"""
    assert layout["has_new_vendor_button"] is False


def test_params_button_lives_in_step_one(layout: dict) -> None:
    """「参数设置」放在第 1 步（并发/超时/保留策略属于"怎么刷"，与固件无关）。"""
    assert layout["has_params_button"] is True
    assert layout["settings_owner_group"].startswith("第 1 步"), layout["settings_owner_group"]


def test_capacity_preflight_is_no_longer_on_the_main_window(layout: dict) -> None:
    """「批量能力预检」已从第 3 步挪进「参数设置」对话框（2026-10-10）。

    主界面上**不再有**这个按钮 —— 它现在紧跟「同时刷几台机器」那一格（预检给出的
    第一条结论就是那一格该填多少）。对话框是**按需构造**的、不属于主窗口的控件树，
    所以"它真的在对话框里、且紧跟那一格"由
    ``test_gui_wizard_dialogs.py::test_capacity_preflight_button_sits_under_max_hosts``
    去证（那边真把对话框建出来再查行号）。

    这里同时钉住"别又长回主界面"：同一个动作在两处各摆一个按钮，用户不知道该点哪个，
    而两者的取值范围一样（都走 ``_wizard_capacity``），并存纯属噪音。
    """
    assert layout["capacity_button_in_window"] is False, layout["wizard_buttons"]
    assert layout["capacity_owner_group"] == "", layout["capacity_owner_group"]


def test_distribution_is_step_three_of_the_four_step_flow(layout: dict) -> None:
    """V1.7：「固件及工具传送」是主线第 ③ 步，**夹在计划与执行之间**。

    顺序有因果，不是排版偏好：

    * 送什么由 ② 生成的计划（目标版本）决定 → ③ 必须在 ② 之后；
    * 目标机默认没装厂商 CLI，不先铺料，④ 会逐台报 ``TOOL_MISSING`` → ③ 必须在 ④ 之前。

    V1.6 曾把它挪出主线并摆在扫描之前，那条路会让"④ 执行"在没有工具的目标机上整批失败。
    """
    assert layout["distribute_owner_group"].startswith("第 3 步"), layout["distribute_owner_group"]
    assert layout["has_distribute_button"] is True
    assert layout["action_groups"].get("distribute", 0) >= 1
    # 一键升级的文案要带上第 ③ 步（否则用户不知道一键流程里也会铺料）
    assert "③ 传送" in layout["one_click_text"], layout["one_click_text"]
    # 「送到哪个目录」仍要写在界面上（用户不该为了确认目录去翻配置文件）
    assert "/" in layout["distribute_dir_hint"], layout["distribute_dir_hint"]


def test_distribute_button_sits_between_plan_and_upgrade(layout: dict) -> None:
    """按钮的**横向顺序**必须是 ② 生成计划 → ③ 固件及工具传送 → ④ 执行升级。

    只断言"都在第 3 步"是不够的：同一组里的先后顺序正是这条需求的全部内容。
    """
    order = layout["step_three_button_order"]
    assert order, "没找到第 3 步的主线按钮（顺序断言会变成空转）"
    assert order.index("② 生成计划") < order.index("③ 固件及工具传送"), order
    assert order.index("③ 固件及工具传送") < order.index("④ 执行升级"), order


def test_tool_library_has_an_entry_on_the_main_path(layout: dict) -> None:
    """工具库（<固件仓库>/tools/）要有主路径入口。

    传送不再弹对话框，工具库的管理入口就必须挪到主路径上 —— 否则
    "厂商 CLI 要上传"这件事在界面上没有任何落点。
    """
    assert layout["has_tool_library_button"] is True


def test_scan_without_products_searches_every_device_type(layout: dict) -> None:
    """V1.5：第 2 步不选产品型号时，扫描**全部**设备类型（不再拦住用户）。

    现场最常见的第一个动作就是"先看看这批机器上有哪些卡"，先逼用户猜型号
    等于把工具堵在门口。选了型号才收窄到这几款。
    """
    assert layout["scan_all_rows"] == 2, layout["scan_all_rows"]
    if layout["scan_scoped_rows"] >= 0:
        # 点名了型号才收窄：只留属于该型号的卡
        assert layout["scan_scoped_rows"] == 1, layout["scan_scoped_rows"]
        assert layout["scan_scoped_vendor"] == "broadcom", layout["scan_scoped_vendor"]
    # 收起时第 2 步的标题要写明"不指定＝扫全部"，否则用户会以为没选就不能扫
    assert "尚未选择产品型号" in layout["step2_title"]


def test_one_click_upgrade_replaces_the_legacy_name(layout: dict) -> None:
    """「一条龙刷写」改名为「一键升级」，且旧名字不该残留。"""
    assert layout["has_one_click_button"] is True
    assert layout["has_legacy_one_click_button"] is False
    # V1.7：一键升级 = ① 扫描 → ② 计划 → ③ 传送 → ④ 执行 四步
    for marker in ("①", "②", "③", "④"):
        assert marker in layout["one_click_text"], layout["one_click_text"]


def test_device_table_has_an_estimate_column(layout: dict) -> None:
    """设备表要有「预估耗时」列 —— 用户靠它判断这一批要刷多久。"""
    assert "预估耗时" in layout["device_headers"]
    assert layout["scan_estimate"] not in ("", "—"), layout["scan_estimate"]


def test_log_tab_groups_by_host(layout: dict) -> None:
    """日志页要有"查看哪个 Job"与"按主机 / IP"两个下拉。"""
    assert layout["log_source_items"], layout["log_source_items"]
    assert layout["log_source_items"][0].startswith("（本次运行")
    assert any("全部主机" in item for item in layout["log_host_items"])
    assert layout["log_buckets"], "启动日志没有被分桶（按 IP 归类的前提）"


# ---------------------------------------------------------------------- #
# 展示层小工具（纯函数）
# ---------------------------------------------------------------------- #
def test_guess_version_reads_the_version_out_of_a_filename() -> None:
    """文件名猜版本只是**预填值**：猜不出来就返回空串，绝不瞎猜一个。"""
    from gui.main import _guess_version

    assert _guess_version("Image_2.10.0.6_RAID-Linkdata_3260-10i.bin") == "2.10.0.6"
    assert _guess_version("9560-16i-7.20.bin") == "7.20"
    assert _guess_version("firmware.bin") == ""


def test_estimate_text_explains_itself_instead_of_being_blank() -> None:
    """预估耗时取不到时要写清原因（"待生成计划"），而不是留一个空格。"""
    from gui.main import _estimate_text

    assert _estimate_text(None, planned=False) == "待生成计划"
    assert _estimate_text(None, planned=True) == "—"
    assert _estimate_text(0, planned=True) == "—"
    assert _estimate_text(95, planned=True) == "1 分 35 秒"


# ---------------------------------------------------------------------- #
# 『任务执行』页：两栏布局（左栏已移除）+ 右侧编排栏可调宽（现场"表格被挤没了"）
# ---------------------------------------------------------------------- #
def _execution_window():
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import _TAB_EXECUTION, MainWindow

    QApplication.instance() or QApplication([])
    window = MainWindow()
    window.resize(1500, 900)
    window.show()
    window._goto_tab(_TAB_EXECUTION)
    for _ in range(3):
        QApplication.processEvents()
    return window


def test_execution_tab_is_two_pane_without_the_left_sidebar() -> None:
    """执行页**不再有**左栏「测试主机」，中间任务表吃掉左栏让出的宽度。

    现场痛点是"服务器表被左栏吃掉一截"：左栏按集群/型号归类，机器少时几乎没用，
    却固定占 220px。直接移除后，两栏 = 中间任务表 + 右侧升级编排。
    """
    window = _execution_window()
    splitter = window.execution_splitter

    assert splitter.count() == 2, f"执行页应为两栏，实际 {splitter.count()}"
    assert not hasattr(window, "execution_sidebar"), "左栏「测试主机」应已移除"
    assert not hasattr(window, "execution_group_tree"), "归类树应随左栏一并移除"
    # 中间表必须是较宽的一栏（右侧编排默认 420）。
    assert splitter.sizes()[0] > splitter.sizes()[1], splitter.sizes()


def test_execution_splitter_remembers_user_dragged_widths() -> None:
    """用户拖过的栏宽必须**扛得住窗口缩放**，否则拖了也白拖。"""
    from PySide6.QtWidgets import QApplication

    window = _execution_window()
    # 拖到 600 需要几何上放得下：中间任务表有 ≈964px 硬最小宽（保产品型号列），
    # 1500 宽的窗口里右栏最多只能拖到 ≈500 —— 把窗口拉宽到 1800 再模拟拖动。
    window.resize(1800, 900)
    for _ in range(3):
        QApplication.processEvents()
    splitter = window.execution_splitter
    total = splitter.width()

    # ⚠️ 不能写死"拖完一定是 600"：Qt 把窗口宽度卡在**屏幕宽**以内 ——
    #    本机真实屏幕（1536×864）下窗口只到 1539，中间任务表的最小宽又吃掉 964，
    #    于是 setSizes 请求 600 实际只分到 545。用例在 offscreen（默认 800×800、
    #    不限制窗口）下绿、单独跑就红；全量跑时 QApplication 早已被别的用例以
    #    offscreen 建好，所以它"看起来一直是对的"（2026-09-30 踩过）。
    #    判据取**实际分配结果**，两种环境都成立。
    splitter.setSizes([total - 600, 600])
    window._on_execution_splitter_moved(0, 0)
    dragged = splitter.sizes()[1]
    assert dragged >= 300, f"右栏被压到 {dragged}，低于下限 300"
    assert window._exec_pane_widths["right"] == dragged, (
        f"拖到 {dragged} 后没被记住（记成了 {window._exec_pane_widths['right']}）"
    )

    window.resize(1700, 900)
    for _ in range(3):
        QApplication.processEvents()
    assert splitter.sizes()[1] == dragged, "窗口尺寸变化后右栏宽没按记忆值还原"
    assert splitter.sizes()[0] > splitter.sizes()[1], "左栏（中间任务表）应吃掉剩余宽度"


def test_execution_right_panel_is_wider_than_before() -> None:
    """右侧「升级编排」的上下限都放宽了（原来 280~360 会把事件流挤成一条竖线）。"""
    window = _execution_window()
    panel = window.execution_right_panel
    assert panel.minimumWidth() == 300
    assert panel.maximumWidth() >= 700


# ---------------------------------------------------------------------- #
# 第 2 步「机器是否重启」：表格里逐行必选（未选不得生成计划）
# ---------------------------------------------------------------------- #
def _column_of(w, header: str) -> int:
    """按**表头名**取第 2 步表格的列号。

    列号会随表头调整而漂（2026-10-16 组件同升给版本列加了一列 CPLD），写死就会
    测错列 —— 而且测错列的用例往往是"通过"的，直到有人手工核对才发现。
    """
    headers = [
        w.firmware_table.horizontalHeaderItem(c).text()
        for c in range(w.firmware_table.columnCount())
    ]
    return headers.index(header)


def _seed_reboot_row(w):
    """让表格里出现一行（选中配置表第一个有固件的产品），返回 (产品键, 该行重启下拉)。"""
    from PySide6.QtWidgets import QComboBox

    from firmware_manager.catalog import versions_of

    items = w.products_combo.items()
    root = __import__("pathlib").Path(w.firmware_edit.text())
    key = next(
        k
        for k, _label in items
        if w._catalog is not None
        and w._catalog.get(k) is not None
        and versions_of(root, w._catalog.get(k))
    )
    w.products_combo.set_selected([key])
    combo = w.firmware_table.cellWidget(0, _column_of(w, "机器是否重启"))
    assert isinstance(combo, QComboBox), "「机器是否重启」列应是下拉"
    return key, combo


def test_reboot_column_is_per_product_and_required() -> None:
    """「机器是否重启」在表格里**逐产品一行一个**，且是必选（无隐式默认）。

    重启与否由固件决定，故做成每行一选；不给默认值 —— 猜错两个方向都有代价
    （该重启不重启 → 新固件不生效；不该重启却重启 → 白停机）。
    未选时 ``_require_reboot_choices()`` 返回 ``None`` 并要求调用方中止。
    """
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    w = MainWindow()
    # 未选时的提示走 ``_warn``（真实现是模态弹窗，测试里必须换掉，否则会挂住）。
    warns: list[str] = []
    w._warn = lambda m: warns.append(str(m))

    headers = [
        w.firmware_table.horizontalHeaderItem(c).text()
        for c in range(w.firmware_table.columnCount())
    ]
    assert headers == [
        "产品型号",
        "固件目录",
        "目标版本",
        "CPLD 目标版本",
        "机器是否重启",
        "生效方式",
        "状态",
    ], "每组件一列版本（同升时两列都要选），列序固定"

    key, combo = _seed_reboot_row(w)

    # 初始 = 占位项，data 为 None → 视为"未选"
    assert combo.currentData() is None, "必选项不应有隐式默认值"
    assert w._require_reboot_choices() is None, "未选时应返回 None（调用方据此中止）"
    assert warns and "机器是否重启" in warns[-1], "未选必须给出可执行的提示"

    # 下拉里必须有明确的「是」「否」两项，选后能读到布尔值
    assert combo.findData(True) > 0 and combo.findData(False) > 0
    combo.setCurrentIndex(combo.findData(True))
    assert w._require_reboot_choices() == {key: True}
    combo.setCurrentIndex(combo.findData(False))
    assert w._require_reboot_choices() == {key: False}


def test_reboot_column_feeds_each_product_independently_and_ready_line() -> None:
    """就绪行按"已选产品里有几个还没选"报警；逐产品的选择彼此独立。

    现场口径：选完产品型号后，表格里**每个产品**都要选「机器是否重启」。
    """
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication, QComboBox

    from firmware_manager.catalog import versions_of
    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    w = MainWindow()
    w._warn = lambda m: None
    w.resize(1500, 900)
    w.show()
    for _ in range(3):
        QApplication.processEvents()

    root = __import__("pathlib").Path(w.firmware_edit.text())
    keys = [
        k
        for k, _label in w.products_combo.items()
        if w._catalog is not None
        and w._catalog.get(k) is not None
        and versions_of(root, w._catalog.get(k))
    ][:2]
    if len(keys) < 2:  # pragma: no cover - 需要两个有固件的型号才能验独立性
        pytest.skip("配置表里少于两个有固件的型号")
    w.products_combo.set_selected(keys)
    for _ in range(3):
        QApplication.processEvents()

    # 两行都未选 → 就绪行显 ✗ 且报还差 2 个
    assert "机器是否重启 ✗（还差 2 个）" in w.ready_label.text(), w.ready_label.text()

    # 第 1 行选「是」、第 2 行选「否」→ 两者互不影响
    reboot_col = _column_of(w, "机器是否重启")
    row0 = w.firmware_table.cellWidget(0, reboot_col)
    row1 = w.firmware_table.cellWidget(1, reboot_col)
    assert isinstance(row0, QComboBox) and isinstance(row1, QComboBox)
    row0.setCurrentIndex(row0.findData(True))
    for _ in range(2):
        QApplication.processEvents()
    assert "机器是否重启 ✗（还差 1 个）" in w.ready_label.text(), w.ready_label.text()

    row1.setCurrentIndex(row1.findData(False))
    for _ in range(2):
        QApplication.processEvents()
    assert "机器是否重启 ✓" in w.ready_label.text(), w.ready_label.text()

    choices = w._require_reboot_choices()
    assert choices == {keys[0]: True, keys[1]: False}, "逐产品的选择必须彼此独立"
