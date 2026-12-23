"""V1.3 向导对话框的按钮级冒烟：主机清单 / 参数设置 / 导入固件镜像。

这三处改动都是"**点了按钮到底行不行**"那一类：

* 主机清单的「纳管」改成下拉、「密码」改成掩码输入框（需求 9）——
  控件换了，读回单元格的方式也必须跟着换，否则会出现"界面能改、保存后没生效"；
* 参数设置新增「恢复默认配置」，并且**取消勾选 + 保存 = 恢复默认**（需求 2）——
  这条最容易写成"只改界面不落盘"；
* 导入固件镜像不再依赖"先在第 2 步选产品"（需求 4）—— 旧版会在这里弹
  "请先选择产品型号"，用户第一次装工具时正是先有 .bin 才选型号。

做法与 ``test_gui_layout.py`` 一致：跑在**子进程**里（无头 Linux 上
``QFontDatabase`` 会让解释器直接 abort），把 ``QDialog.exec`` 换成替身，
再调**真实的 slot**，最后读真实的落盘结果。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.failure_scenario

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

_ROOT = Path(__file__).resolve().parent.parent
_MARK = "<<<GUI_WIZARD_DIALOGS>>>"
_QT_ABORT_HINTS = (
    "could not load the Qt platform plugin",
    "could not connect to display",
    "xcb",
    "Aborted",
    "This application failed to start",
)


def _run_dialogs() -> dict:
    script = f'''
import json, shutil, sys, tempfile
from pathlib import Path

sys.path.insert(0, {str(_ROOT)!r})

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QDialog, QFormLayout, QLabel, QLineEdit, QListWidget, QPushButton, QTableWidget

import gui.main as gm
import gui.build as gb
import gui.refresh as gr
import gui.wizard as gw

RESULT = {{}}
tmp = Path(tempfile.mkdtemp())

app = QApplication([])

# ---- 替身：不弹真窗 ----
#: ``next_open`` 一次性优先返回：同一个 slot 里可能连着弹两次文件框
#: （导入固件镜像 → 再点「导入工具…」），用一个开关切不过来。
PICKED = {{"bin": None, "tools": [], "next_open": None}}
MODE = {{"settings": "uncheck"}}

class _StubFiles:
    @staticmethod
    def getOpenFileName(*_a, **_k):
        nxt = PICKED.get("next_open")
        if nxt:
            PICKED["next_open"] = None
            return (str(nxt), "所有文件 (*)")
        return (str(PICKED["bin"] or ""), "固件镜像 (*.bin)")
    @staticmethod
    def getOpenFileNames(*_a, **_k):
        return ([str(path) for path in PICKED["tools"]], "所有文件 (*)")
    @staticmethod
    def getSaveFileName(*_a, **_k):
        return ("", "")
    @staticmethod
    def getExistingDirectory(*_a, **_k):
        return ""

#: ⚠️ 必须替换**每一个**含 ``QFileDialog`` 的 GUI 模块，不能只替换 ``gui.main``：
#: V1.24 把向导拆成了 mixin（``main.py`` / ``wizard.py`` / ``build.py`` / ``refresh.py``
#: 各有自己的 ``from PySide6.QtWidgets import QFileDialog``），而
#: ``_wizard_upload_firmware`` 已经搬到 ``gui/wizard.py`` —— 只替换 ``gui.main`` 时，
#: 它拿到的仍是**真实** QFileDialog，于是在无头环境里弹原生模态文件框、
#: 子进程永久等待 → 跑满 300s 超时 → 本文件 24 个用例**连带全部 ERROR**
#: （且报错只说"子进程没给结果"，看不出卡在哪）。
for _mod in (gm, gw, gb, gr):
    _mod.QFileDialog = _StubFiles


def _step(name):
    """分段哨兵：子进程一旦挂住，父进程靠"最后一段"定位（见 ``_run_dialogs``）。

    为什么需要它 —— 子进程脚本是**一整段**黑盒，中间没有任何输出：
    挂住时父进程只拿到一个 ``TimeoutExpired``，要人工插探针重跑 5 分钟
    才知道卡在哪一行。每段打一行，超时消息里就能直接带出"卡在第几段"。
    """
    print("<<<STEP>>> " + name, flush=True)


def _tool_label(dialog):
    """取对话框里那行「管理工具：…」文案（工具与产品的关联状态就写在它上面）。"""
    for label in dialog.findChildren(QLabel):
        if label.text().startswith("管理工具："):
            return label.text()
    return ""


def _click(dialog, text):
    for button in dialog.findChildren(QPushButton):
        if button.text() == text:
            button.click()
            return True
    return False


def _field_row(form, predicate):
    """在 ``QFormLayout`` 的**字段列**里找第一个满足 ``predicate`` 的行号（找不到返回 -1）。

    字段列里放的可能是控件本身（如勾选框），也可能是一层 ``QHBoxLayout``
    （本项目每一行都是 ``form.addRow(row_layout)``）—— 两种都要下钻，否则
    "行号"会因为写法不同而查不到。
    """
    for row in range(form.rowCount()):
        item = form.itemAt(row, QFormLayout.ItemRole.FieldRole)
        if item is None:
            continue
        widget = item.widget()
        if widget is not None and predicate(widget):
            return row
        layout = item.layout()
        if layout is not None:
            for index in range(layout.count()):
                child = layout.itemAt(index).widget()
                if child is not None and predicate(child):
                    return row
    return -1


def _row_gap(form, anchor_text, button_text):
    """「按钮」那一行与「锚点」那一行相差几行；任一行找不到就返回 ``None``。"""
    anchor = _field_row(form, lambda w: isinstance(w, QCheckBox) and w.text() == anchor_text)
    button = _field_row(form, lambda w: isinstance(w, QPushButton) and w.text() == button_text)
    if anchor < 0 or button < 0:
        return None
    return button - anchor


def _accept(dialog):
    """替身 exec：按窗口标题分派，模拟"用户点了确定"。"""
    title = dialog.windowTitle()
    _step("对话框：" + title)
    if title.startswith("主机清单"):
        table = dialog.findChild(QTableWidget)
        headers = [table.horizontalHeaderItem(c).text() for c in range(table.columnCount())]
        enabled_col = headers.index("纳管")
        pwd_col = headers.index("密码")
        RESULT["enabled_widget"] = type(table.cellWidget(0, enabled_col)).__name__
        RESULT["enabled_options"] = [
            table.cellWidget(0, enabled_col).itemText(i)
            for i in range(table.cellWidget(0, enabled_col).count())
        ]
        RESULT["enabled_initial"] = table.cellWidget(0, enabled_col).currentText()
        RESULT["password_widget"] = type(table.cellWidget(0, pwd_col)).__name__
        RESULT["password_echo"] = table.cellWidget(0, pwd_col).echoMode().name
        RESULT["password_initial"] = table.cellWidget(0, pwd_col).text()
        RESULT["column_widths"] = [
            table.columnWidth(c) for c in range(table.columnCount())
        ]
        # BMC 三列（2026-10-14）：表头在、密码同样是掩码且不回显
        bmc_addr_col = headers.index("BMC地址/IP")
        bmc_user_col = headers.index("BMC用户名")
        bmc_pwd_col = headers.index("BMC密码")
        RESULT["bmc_headers_present"] = all(
            name in headers for name in ("BMC地址/IP", "BMC用户名", "BMC密码")
        )
        RESULT["bmc_password_widget"] = type(table.cellWidget(0, bmc_pwd_col)).__name__
        RESULT["bmc_password_echo"] = table.cellWidget(0, bmc_pwd_col).echoMode().name
        RESULT["bmc_password_initial"] = table.cellWidget(0, bmc_pwd_col).text()
        # 模拟用户操作：把第 1 台改成不纳管，并填 SSH / BMC 两个新密码
        table.cellWidget(0, enabled_col).setCurrentText("否")
        table.cellWidget(0, pwd_col).setText("s3cret-pw")
        table.item(0, bmc_addr_col).setText("10.10.0.1")
        table.item(0, bmc_user_col).setText("ADMIN")
        table.cellWidget(0, bmc_pwd_col).setText("bmc-pw-1")
    elif title.startswith("参数设置"):
        checks = dialog.findChildren(QCheckBox)
        # 逐项的中文名（勾选框文字）—— 用来钉住「内网带宽」这类已移除的项不再出现。
        RESULT["settings_labels"] = [box.text() for box in checks]
        # 「批量能力预检」按钮（2026-10-10 从第 3 步挪进来）：
        # **只查存在与行号，绝不点它** —— 它真跑起来会弹 QMessageBox，
        # 子进程里那是真模态窗，会挂到 300s 超时（本文件曾经栽过这个坑）。
        RESULT["settings_buttons"] = [b.text() for b in dialog.findChildren(QPushButton)]
        _form = dialog.findChild(QFormLayout)
        RESULT["capacity_row_gap"] = _row_gap(_form, "同时刷几台机器", "批量能力预检")
        if MODE["settings"] == "restore_button":
            RESULT["has_restore_button"] = _click(dialog, "恢复默认配置")
            RESULT["checks_after_restore"] = [box.isChecked() for box in checks]
        else:
            # 不点按钮，直接**取消全部勾选**再保存 —— 勾选框的语义就是
            # "这一项我显式改过"，取消勾选即"恢复默认"。
            RESULT["checked_before_uncheck"] = [box.isChecked() for box in checks]
            for box in checks:
                box.setChecked(False)
    elif title.startswith("导入固件镜像"):
        # V1.6：这个对话框里多了「导入工具…」—— 上传厂商 CLI 到主控工具库，
        # 并把当前产品型号的「管理工具」关联到它（products.yaml 的 tool 字段）。
        # 2026-10-19：镜像文件也在这个对话框里选（先定组件、再选文件）——
        # 先点「选择文件…」把 .bin 定下来，否则收尾没有可入库的镜像。
        RESULT["source_picked"] = _click(dialog, "选择文件…")
        RESULT["tool_label_before"] = _tool_label(dialog)
        PICKED["next_open"] = PICKED["tool"]
        RESULT["import_tool_clicked"] = _click(dialog, "导入工具…")
        RESULT["tool_label_after"] = _tool_label(dialog)
    elif title.startswith("产品型号与固件"):
        # V1.8：这个只读视图里**不许**再有「同步固件仓库」（它会写 products.yaml）。
        # 这里做**行为**验证：点一下新按钮，配置表必须一个字节都不变 ——
        # 比源码断言更硬（源码断言只能证明"函数体里没调 save_catalog"，
        # 证明不了"点完之后文件真的没被改写"）。
        RESULT["view_buttons"] = [b.text() for b in dialog.findChildren(QPushButton)]
        RESULT["view_labels"] = [lab.text() for lab in dialog.findChildren(QLabel)]
        table = dialog.findChild(QTableWidget)
        RESULT["view_rows"] = table.rowCount() if table is not None else -1
        # 比 **(内容, mtime)** 而不是只比内容：``save_catalog`` 完全可能写出
        # 一份字节相同的文件（它就是"读出来再 dump 回去"），只比内容会漏掉这种写入。
        catalog_file = Path(w._catalog_path())
        before = (catalog_file.read_bytes(), catalog_file.stat().st_mtime_ns)
        RESULT["view_clicked"] = _click(dialog, "检查固件仓库")
        after = (catalog_file.read_bytes(), catalog_file.stat().st_mtime_ns)
        RESULT["view_catalog_unchanged"] = after == before
        # 还要证明**处理器真的跑完了**：只断言"文件没变"的话，
        # 处理器里抛个 NameError（Qt 会吞掉异常、界面表现为"点了没反应"）
        # 也会让用例通过 —— 那种假绿灯最难查。
        RESULT["view_log"] = w.log_view.toPlainText()
    return QDialog.DialogCode.Accepted


QDialog.exec = _accept

from firmware_manager.catalog import ProductCatalog, ProductModel, load_catalog, save_catalog
from firmware_manager.config import load_settings
from firmware_manager.firmware_repo import describe_packages
from firmware_manager.inventory import InventoryEditor, HostDraft
from firmware_manager.settings_editor import save_overrides

_step("即将构造 MainWindow")
w = gm.MainWindow()
warns = []
w._warn = lambda m: warns.append(str(m))

# ====================================================================== #
# 1) 主机清单：纳管下拉 + 密码掩码 + 列宽
# ====================================================================== #
inv = tmp / "hosts.yaml"
editor = InventoryEditor(inv)
editor.upsert(HostDraft(id="srv-a", address="10.0.0.1", username="root", enabled=True))
editor.upsert(HostDraft(id="srv-b", address="10.0.0.2", username="root", enabled=False))
editor.save()
w.inventory_edit.setText(str(inv))
_step("wizard_hosts")
w._wizard_hosts()

after = {{draft.id: draft for draft in InventoryEditor(inv).drafts()}}
RESULT["srv_a_enabled"] = after["srv-a"].enabled
RESULT["srv_a_password"] = after["srv-a"].password
RESULT["srv_a_bmc_address"] = after["srv-a"].bmc_address
RESULT["srv_a_bmc_username"] = after["srv-a"].bmc_username
RESULT["srv_a_bmc_password"] = after["srv-a"].bmc_password
RESULT["srv_b_bmc_address"] = after["srv-b"].bmc_address
RESULT["srv_b_enabled"] = after["srv-b"].enabled
RESULT["hosts_warns"] = list(warns)

# ====================================================================== #
# 2) 参数设置：取消勾选 = 恢复默认；「恢复默认配置」按钮
# ====================================================================== #
cfg = tmp / "settings.yaml"
shutil.copy2(Path("config") / "settings.yaml", cfg)
w.settings_edit.setText(str(cfg))
# shipped 的 settings.yaml 是「全键注释掉、直接跑全默认」的形态 —— 测试需要一
# 份带覆盖项的副本，否则「取消勾选 = 恢复默认」「一键恢复默认」这类用例都没
# 意义。复制完之后**自己种一个**覆盖项（命令超时 2700s），避免与出厂文件的状态
# 耦合 —— 用户真实路径上本来就至少改过一项才会进这个对话框。
save_overrides(cfg, {{"timeout": {{"command_timeout": 2700}}}})
RESULT["max_hosts_before"] = load_settings(cfg).execution.max_hosts
RESULT["overridden_before"] = load_settings(cfg).timeout.command_timeout == 2700

# 2a) 不点按钮，只把勾全取消再保存
MODE["settings"] = "uncheck"
warns.clear()
_step("wizard_settings")
w._wizard_settings()
RESULT["max_hosts_after_uncheck"] = load_settings(cfg).execution.max_hosts
RESULT["uncheck_warns"] = list(warns)

# 2b) 先造一个覆盖项，再点「恢复默认配置」
save_overrides(cfg, {{"timeout": {{"command_timeout": 2700}}}})
RESULT["timeout_before_restore"] = load_settings(cfg).timeout.command_timeout
MODE["settings"] = "restore_button"
warns.clear()
_step("wizard_settings")
w._wizard_settings()
RESULT["timeout_after_restore"] = load_settings(cfg).timeout.command_timeout
RESULT["max_hosts_after_restore"] = load_settings(cfg).execution.max_hosts
RESULT["settings_warns"] = list(warns)
RESULT["backup_exists"] = (cfg.with_name(cfg.name + ".bak")).is_file()

# ====================================================================== #
# 3) 导入固件镜像：不依赖"先选产品"
# ====================================================================== #
repo = tmp / "fw"
repo.mkdir()
image = tmp / "x100-3.0.0.bin"
image.write_bytes(b"\\x02" * 128)
PICKED["bin"] = image

#: 待导入的厂商 CLI。V1.6：「导入固件镜像」里可以直接把它传进主控工具库，
#: 并把该产品型号的「管理工具」关联到它。
tool_file = tmp / "acmecli"
tool_file.write_bytes(b"#!/bin/sh\\n")
PICKED["tool"] = tool_file

# tool 先留空 —— 模拟"刚装好工具、还没关联厂商 CLI"的真实状态，
# 正好验证「导入工具…」把关联写回配置表这一步。
product = ProductModel(
    model="X100",
    vendor="Acme",
    device_type="raid",
    firmware_dir="raid/acme/x100",
    tool="",
    adapter="MockAdapter",
    # 产品型号配置表是 PCI 身份的单一权威：上传后必须原样写进 manifest.identity.pci
    pci_ids=("1ab8:00e6:1ff2:4010",),
)
# 配置表位置是跟着 settings.yaml 推出来的（<其父目录>/products.yaml）
save_catalog(tmp / "products.yaml", ProductCatalog(products=(product,)))

#: 逐字段快照：用来钉住"GUI 对这张表**唯一**允许写的字段是 tool"（V1.8）。
#: 逐字段比而不是整体比 —— 整体比只能说"变了"，说不出"只变了 tool"。
CATALOG_BEFORE = {{}}
for _p in load_catalog(tmp / "products.yaml"):
    CATALOG_BEFORE[_p.key] = _p.to_payload()

w.settings_edit.setText(str(cfg))
w.firmware_edit.setText(str(repo))
w._reload_catalog()

RESULT["selected_before_import"] = list(w.products_combo.selected_keys())
warns.clear()
_step("wizard_upload_firmware")
w._wizard_upload_firmware()

RESULT["import_warns"] = list(warns)
RESULT["manifest_exists"] = (repo / "raid" / "acme" / "x100" / "3.0.0" / "manifest.yaml").is_file()
RESULT["index_exists"] = (repo / "MANIFESTS.sha256").is_file()
# 上传即把 products.yaml 的 pci_ids 写进 manifest —— 否则同型号多版本只能按型号
# 匹配，执行期全库比对必然多命中而阻断（2026-09-28 现场，V1.15）。
import yaml as _yaml
RESULT["manifest_pci"] = _yaml.safe_load(
    (repo / "raid" / "acme" / "x100" / "3.0.0" / "manifest.yaml").read_text(encoding="utf-8")
)["identity"]["pci"]
RESULT["packages"] = [item.target_version for item in describe_packages(repo)]
RESULT["selected_version"] = w._selected_versions.get(product.key)
RESULT["selected_after_import"] = list(w.products_combo.selected_keys())

# ---- 工具：真的落进主控工具库，且关联写回了产品型号配置表 ----
from firmware_manager.catalog import load_catalog as _load_catalog
RESULT["tool_in_library"] = (repo / "tools" / "acmecli").is_file()
RESULT["tool_linked_to_product"] = _load_catalog(tmp / "products.yaml").get(product.key).tool
RESULT["manifest_tool"] = describe_packages(repo)[0].tool


# 写回的范围必须**只有 tool 一列**：型号集合、firmware_dir、vendor、device_type、
# adapter 都属于"支持哪些型号"那一层，只由人工编辑 YAML 维护（V1.8）。
_changed = set()
for _p in _load_catalog(tmp / "products.yaml"):
    _old = CATALOG_BEFORE.get(_p.key, {{}})
    for _field, _value in _p.to_payload().items():
        if _old.get(_field) != _value:
            _changed.add(_field)
RESULT["catalog_changed_fields"] = sorted(_changed)
RESULT["catalog_models_after"] = [p.model for p in _load_catalog(tmp / "products.yaml")]

# ====================================================================== #
# 3b) 「查看产品型号与固件」= **只读**（V1.8）
# ====================================================================== #
# 配置表位置是跟着 settings.yaml 推出来的（<其父目录>/products.yaml）——
# 这里正是上一段写回 tool 字段的那张表，所以"点完没变"是有意义的断言。
warns.clear()
_step("wizard_view_products")
w._wizard_view_products()
RESULT["view_warns"] = list(warns)

# ====================================================================== #
# 4) 固件及工具传送（铺料）：**不弹窗**，按选中产品自动配齐
# ====================================================================== #
# 场景 1 把 srv-a 改成了"不纳管"，传送要的是**启用的**主机，这里先恢复
editor = InventoryEditor(inv)
editor.upsert(HostDraft(id="srv-a", address="10.0.0.1", username="root", enabled=True))
editor.upsert(HostDraft(id="srv-b", address="10.0.0.2", username="root", enabled=True))
editor.save()

captured = {{}}


def _fake_start(*, hosts, items, remote_dir, on_done=None, items_by_host=None):
    """替身：只记录参数，**不起真线程**（真线程会去 SSH 连 10.0.0.x）。"""
    captured["remote_dir"] = remote_dir
    captured["items"] = [(item.kind, item.remote_name) for item in items]
    captured["hosts"] = [host.id for host in hosts]
    captured["has_callback"] = on_done is not None
    #: ``host_id → 该主机自己那一份``：范围判定的结果，见 ``_scoped_distribution``。
    captured["by_host"] = {{
        host_id: [item.remote_name for item in own]
        for host_id, own in (items_by_host or {{}}).items()
    }}


w._start_distribute = _fake_start
warns.clear()
_step("wizard_distribute")
w._wizard_distribute()

RESULT["dist_called"] = bool(captured)
RESULT["dist_remote_dir"] = captured.get("remote_dir")
RESULT["dist_items"] = captured.get("items")
RESULT["dist_hosts"] = captured.get("hosts")
RESULT["dist_warns"] = list(warns)

# ---- V1.12：工具与"它服务的固件"的绑定关系（传送时"工具跟着固件走"的输入）----
# 没有这张映射，`scope_tools_to_host` 只能整批发 —— 一台只插 Broadcom 卡的机器
# 也会收到 ps3cli（现场日志里每台机器都在铺全部工具）。
_t_items, _t_problems, _t_owners = w._product_tool_items(repo, tuple(w._manifests_or_warn()))
RESULT["tool_items"] = sorted(item.remote_name for item in _t_items)
RESULT["tool_owner_names"] = sorted(_t_owners)
RESULT["tool_owner_ids"] = {{name: sorted(ids) for name, ids in _t_owners.items()}}
RESULT["tool_item_problems"] = list(_t_problems)

# 4b) 工具被从库里删掉：固件照传，但必须**在日志里说清**工具没送出去
#     （静默少传一个文件比报错更难查 —— 用户会以为目标机已经有工具了）
from firmware_manager.tool_library import delete_tool as _delete_tool
_delete_tool(repo, "acmecli")
captured.clear()
warns.clear()
w._clear_log()
_step("wizard_distribute")
w._wizard_distribute()
RESULT["dist_without_tool_called"] = bool(captured)
RESULT["dist_without_tool_items"] = captured.get("items")
RESULT["dist_without_tool_log"] = w.log_view.toPlainText()
RESULT["dist_without_tool_warns"] = list(warns)

# 4c) 什么都没选：必须**拦下**并说清"先去第 2 步选产品"，不能起 Worker
w.products_combo.clear_selection()
captured.clear()
warns.clear()
_step("wizard_distribute")
w._wizard_distribute()
RESULT["dist_empty_called"] = bool(captured)
RESULT["dist_empty_warns"] = list(warns)

print("{_MARK}" + json.dumps(RESULT, ensure_ascii=False))
'''
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        # ⚠️ 超时**必须**把"卡在第几段"写进失败消息 —— 否则这条只说"子进程超时"，
        # 排查只能靠人工在脚本里插 print 重跑 5 分钟（2026-09-30 就是这么定位的：
        # 当时挂在"导入工具…"上，根因是 QFileDialog 替身只装到了 gui.main）。
        steps = [
            line[len("<<<STEP>>> ") :]
            for line in (exc.stdout or "").splitlines()
            if line.startswith("<<<STEP>>> ")
        ]
        raise AssertionError(
            f"子进程跑满 300s 没结束 —— 大概率是某个对话框/文件框没被替身覆盖，"
            f"在无头环境里弹了原生模态框。\n"
            f"已完成 {len(steps)} 段，卡在下一段之后（最后一段：{steps[-1] if steps else '无'}）：\n"
            + "\n".join(f"  {i}. {s}" for i, s in enumerate(steps, 1))
            + f"\n---- 子进程输出尾部 ----\n{((exc.stdout or '') + (exc.stderr or ''))[-1500:]}"
        ) from None
    for line in (completed.stdout or "").splitlines():
        if line.startswith(_MARK):
            return json.loads(line[len(_MARK) :])
    blob = f"{completed.stdout}\n{completed.stderr}"
    if any(hint.lower() in blob.lower() for hint in _QT_ABORT_HINTS):
        pytest.skip(f"当前环境起不了 Qt（{completed.returncode}）：{blob.strip()[:400]}")
    steps = [
        line[len("<<<STEP>>> ") :]
        for line in (completed.stdout or "").splitlines()
        if line.startswith("<<<STEP>>> ")
    ]
    raise AssertionError(
        f"子进程没给出结果（退出码 {completed.returncode}）；"
        f"已完成 {len(steps)} 段（最后一段：{steps[-1] if steps else '无'}）：\n{blob[:2500]}"
    )


@pytest.fixture(scope="module")
def dialogs() -> dict:
    return _run_dialogs()


# ---------------------------------------------------------------------- #
# 主机清单（需求 9）
# ---------------------------------------------------------------------- #
def test_managed_flag_is_a_dropdown(dialogs: dict) -> None:
    """「纳管」必须是**下拉**：手打的话 ``是`` / ``y`` / ``yes`` 都进得来，
    而解析侧只认"否"以外的一切 —— 写错的人以为关掉了，机器照样被刷。"""
    assert dialogs["enabled_widget"] == "QComboBox"
    assert dialogs["enabled_options"] == ["是", "否"]
    assert dialogs["enabled_initial"] == "是"


def test_managed_flag_round_trips(dialogs: dict) -> None:
    """下拉选「否」必须真的落盘成 enabled=false，且不影响另一台。"""
    assert dialogs["srv_a_enabled"] is False
    assert dialogs["srv_b_enabled"] is False  # 原本就是 false，别被顺手打开


def test_password_column_is_masked_and_not_echoed_back(dialogs: dict) -> None:
    """密码列用掩码输入框；已保存的密码**不回显**到界面上。"""
    assert dialogs["password_widget"] == "QLineEdit"
    assert dialogs["password_echo"] == "Password"
    assert dialogs["password_initial"] == ""


def test_password_typed_in_the_grid_is_saved(dialogs: dict) -> None:
    assert dialogs["srv_a_password"] == "s3cret-pw"


def test_bmc_columns_exist_and_password_is_masked(dialogs: dict) -> None:
    """BMC 三列必须在表格里；BMC 密码与 SSH 密码同样是掩码、不回显明文。"""
    assert dialogs["bmc_headers_present"] is True
    assert dialogs["bmc_password_widget"] == "QLineEdit"
    assert dialogs["bmc_password_echo"] == "Password"
    assert dialogs["bmc_password_initial"] == ""


def test_bmc_values_typed_in_the_grid_are_saved(dialogs: dict) -> None:
    """列号改成 headers.index 之后，BMC 三列仍必须真的落到清单里（2026-10-14）。"""
    assert dialogs["srv_a_bmc_address"] == "10.10.0.1"
    assert dialogs["srv_a_bmc_username"] == "ADMIN"
    assert dialogs["srv_a_bmc_password"] == "bmc-pw-1"
    # 没填 BMC 的另一台不应被凭空造出 BMC 字段
    assert dialogs["srv_b_bmc_address"] is None


def test_inventory_dialog_has_no_failure_warning(dialogs: dict) -> None:
    assert dialogs["hosts_warns"] == [], dialogs["hosts_warns"]


def test_inventory_columns_have_explicit_widths(dialogs: dict) -> None:
    """数据列宽要逐列给（默认等宽会把「OS地址/IP」压成 "10.0.0.…"）。

    2026-10-03 首列新增「选择」(复选框) 与「序号」两列；2026-10-15 把序号**并进首列
    复选框的文字**（复选框一列 + 自动序号又一列 + 表格自带行号 = 表头下并排三个数字），
    列数因此回到 11。首列放得下复选框 + 两位数即可，不参与"数据列不被压窄"这条
    护栏，故只从第 2 列（主机 ID）起校验下限。列数由 7→9→12→11 一并钉住
    （2026-10-14 新增 BMC 地址/用户名/密码三列）：列位变动是设计，意外多/少一列则应在这里红。
    """
    assert len(dialogs["column_widths"]) == 11
    assert min(dialogs["column_widths"][1:]) >= 60, dialogs["column_widths"]


# ---------------------------------------------------------------------- #
# 参数设置（需求 2）
# ---------------------------------------------------------------------- #
def test_settings_dialog_offers_restore_defaults(dialogs: dict) -> None:
    assert dialogs["has_restore_button"] is True
    # 点完「恢复默认配置」表单里不应再有任何勾选
    assert dialogs["checks_after_restore"], "表单里没有可勾选项？"
    assert not any(dialogs["checks_after_restore"])


def test_unchecking_a_field_restores_it_on_save(dialogs: dict) -> None:
    """**取消勾选 + 保存 = 恢复默认** —— 勾选框的语义必须与文件内容一致。

    旧版取消勾选后文件里那行仍然生效：界面显示"没改过"、行为却按改过的来，
    这是覆盖型配置最容易骗人的地方。
    """
    assert any(dialogs["checked_before_uncheck"]), "打开时应当有已覆盖项被勾上"
    assert dialogs["max_hosts_after_uncheck"] == 10
    assert dialogs["uncheck_warns"] == [], dialogs["uncheck_warns"]


def test_restore_defaults_actually_writes_back(dialogs: dict) -> None:
    """按钮只改表单，真正落盘在「保存」—— 保存后必须回到代码默认值。"""
    assert dialogs["overridden_before"] is True
    assert dialogs["timeout_before_restore"] == 2700
    assert dialogs["timeout_after_restore"] == 1800
    assert dialogs["max_hosts_after_restore"] == 10
    assert dialogs["settings_warns"] == [], dialogs["settings_warns"]
    assert dialogs["backup_exists"] is True


def test_settings_dialog_no_longer_offers_the_bandwidth_field(dialogs: dict) -> None:
    """「内网带宽」已从参数设置里移除（估算改用自动实测的真实吞吐）。

    行为层判据：真把对话框建出来、读它的勾选框文案 —— 只断言 ``EXPOSED_FIELDS``
    里没有这一项是不够的（表单完全可能从别处再补一行）。
    """
    labels = dialogs["settings_labels"]
    assert labels, "参数设置对话框里一个字段都没读到"
    assert [text for text in labels if "内网带宽" in text] == [], labels
    assert [text for text in labels if "带宽" in text] == [], labels


def test_capacity_preflight_button_sits_under_max_hosts(dialogs: dict) -> None:
    """「批量能力预检」在「参数设置」里，且**紧跟**「同时刷几台机器」（2026-10-10）。

    位置本身就是这条需求的内容：预检报告的第一条结论就是"这一格该填多少"
    （``CapacityReport`` 的"单次并发不要超过几台"）。摆在别的页签上，用户得自己
    把两件事对上；隔着几行也一样。

    ``capacity_row_gap`` 为 ``None`` 表示**根本没找到按钮**（字段被挪走时按钮会
    静默消失，见 ``gui/wizard.py::_CAPACITY_ANCHOR_FIELD`` 的注释）——
    所以这里断言的是"正好差 1 行"，不是"差值 ≥ 0"。
    """
    assert "批量能力预检" in dialogs["settings_buttons"], dialogs["settings_buttons"]
    assert dialogs["capacity_row_gap"] == 1, dialogs["capacity_row_gap"]


# ---------------------------------------------------------------------- #
# 导入固件镜像（需求 4）
# ---------------------------------------------------------------------- #
def test_import_does_not_require_a_preselected_product(dialogs: dict) -> None:
    """导入前一个产品都没选 —— 这正是第一次装工具时的真实顺序。"""
    assert dialogs["selected_before_import"] == []
    assert dialogs["import_warns"] == [], dialogs["import_warns"]


def test_import_creates_the_directory_and_classifies_it(dialogs: dict) -> None:
    """按配置表的固件目录自动建目录、写 manifest、刷新索引。"""
    assert dialogs["manifest_exists"] is True
    assert dialogs["index_exists"] is True
    assert dialogs["packages"] == ["3.0.0"]


def test_import_selects_the_product_and_the_new_version(dialogs: dict) -> None:
    """导入完自动勾上该产品并选中刚传的版本 —— "导入 → 扫描 → 升级"是一条连续路径。"""
    assert dialogs["selected_after_import"], "导入后没有自动勾选产品"
    assert dialogs["selected_version"] == "3.0.0"


def test_import_writes_product_pci_ids_into_manifest(dialogs: dict) -> None:
    """products.yaml 是 PCI 身份的单一权威：上传即写进 ``manifest.identity.pci``。

    向导不带 PCI 时，每个新版本的 ``identity.pci`` 恒为空 —— 同型号多版本只能按
    型号匹配，执行期全库比对必然多命中而阻断（2026-09-28 现场，V1.15）。
    """
    assert dialogs["manifest_pci"] == [
        {"vendor": "1ab8", "device": "00e6", "subvendor": "1ff2", "subdevice": "4010"}
    ], dialogs["manifest_pci"]


# ---------------------------------------------------------------------- #
# 导入工具 + 关联产品型号（V1.6 新增）
# ---------------------------------------------------------------------- #
def test_import_dialog_offers_a_tool_import_button(dialogs: dict) -> None:
    """「导入固件镜像」里要有「导入工具…」，且没关联工具时如实说明。"""
    assert dialogs["import_tool_clicked"] is True
    assert "未指定" in dialogs["tool_label_before"], dialogs["tool_label_before"]


def test_imported_tool_lands_in_the_master_tool_library(dialogs: dict) -> None:
    """工具被拷进 ``<固件仓库>/tools/``（主控工具库）—— 传送与升级都从这里取。"""
    assert dialogs["tool_in_library"] is True


def test_imported_tool_is_linked_to_the_product(dialogs: dict) -> None:
    """工具要**关联到产品型号**：写进 ``products.yaml`` 的 ``tool`` 字段。

    这一步是"这张卡用哪个厂商 CLI"的唯一出处 —— 传送按它取文件、
    manifest 的 ``tool:`` 也按它写。只上传不关联的话，传送时仍然不知道
    该把哪个工具送给目标机。
    """
    assert dialogs["tool_linked_to_product"] == "acmecli", dialogs["tool_linked_to_product"]
    # 关联之后入库的 manifest 也带上同一个工具名（两边不会各说各话）
    assert dialogs["manifest_tool"] == "acmecli"
    assert dialogs["import_warns"] == [], dialogs["import_warns"]


# ---------------------------------------------------------------------- #
# 固件及工具传送（铺料）：不弹窗，按选中产品自动配齐
# ---------------------------------------------------------------------- #
def test_distribute_needs_no_dialog_and_collects_everything(dialogs: dict) -> None:
    """**不弹窗**：要传什么由"第 2 步选了哪些产品、各刷到哪一版"决定。

    固件取自选中产品的目标版本，工具取自这些产品 ``tool`` 字段在工具库里的
    同名文件 —— 答案是确定的，再让人在对话框里勾一遍只是多一个出错的地方。
    """
    assert dialogs["dist_called"] is True
    assert dialogs["dist_remote_dir"] == "/tmp/fwmanager/dist"
    kinds = {kind for kind, _name in dialogs["dist_items"]}
    assert kinds == {"firmware", "tool"}, dialogs["dist_items"]
    assert any(name.endswith("acmecli") for _kind, name in dialogs["dist_items"])
    assert dialogs["dist_hosts"] == ["srv-a", "srv-b"]
    assert dialogs["dist_warns"] == [], dialogs["dist_warns"]


def test_tool_items_are_bound_to_the_firmware_that_needs_them(dialogs: dict) -> None:
    """工具项必须带出 ``工具名 → 需要它的 firmware_id`` 的映射（V1.12）。

    这是"一台只插 Broadcom 卡的机器不会收到 ``ps3cli``"那条规则的**输入**：
    没有这张映射，``scope_tools_to_host`` 只能整批发（退回旧行为），
    而现场症状正是"每台机器都在铺全部工具"。

    工具名取自 Manifest 的 ``upgrade.tool`` —— 与固件用的是同一份依据，
    不会出现"固件是 A 型号的、工具却是 B 型号的"。
    """
    assert dialogs["tool_items"] == ["acmecli"], dialogs["tool_items"]
    assert dialogs["tool_owner_names"] == ["acmecli"], dialogs["tool_owner_names"]
    assert dialogs["tool_item_problems"] == [], dialogs["tool_item_problems"]
    # 每个工具至少绑一个固件 id，否则映射是空的、等于没绑
    assert all(dialogs["tool_owner_ids"].values()), dialogs["tool_owner_ids"]


def test_distribute_reports_a_missing_tool_instead_of_silently_skipping(dialogs: dict) -> None:
    """工具不在库里时，固件照传，但**必须在日志里点名**。

    静默少传一个文件比报错更难查：用户会以为目标机已经有工具了，
    然后对着"全部 Adapter 发现失败"去排查网络。
    """
    assert dialogs["dist_without_tool_called"] is True
    kinds = {kind for kind, _name in dialogs["dist_without_tool_items"]}
    assert kinds == {"firmware"}, dialogs["dist_without_tool_items"]
    assert "不在主控工具库里" in dialogs["dist_without_tool_log"], dialogs["dist_without_tool_log"]


def test_distribute_stops_when_there_is_nothing_to_send(dialogs: dict) -> None:
    """产品没选、工具也没配 → 拦下并给出可执行的下一步，不起 Worker。"""
    assert dialogs["dist_empty_called"] is False
    assert dialogs["dist_empty_warns"], "没东西可传时必须给出可读提示"


# ---------------------------------------------------------------------- #
# 「查看产品型号与固件」= 只读（V1.8）
# ---------------------------------------------------------------------- #
def test_import_tool_writes_only_the_tool_field(dialogs: dict) -> None:
    """「导入工具…」是 GUI 对这张表**唯一**允许写的字段（V1.8）。

    它是 V1.6 的现场需求：上传厂商 CLI 时顺手把"这张卡用哪个工具"记下来，
    省得用户再去手改 YAML。但它**只该改这一列** —— ``model`` / ``vendor`` /
    ``device_type`` / ``firmware_dir`` / ``adapter`` 都属于"支持哪些型号"那一层，
    只由人工编辑维护；动它们等于绕过 V1.8 的口径把型号列表改了。

    这条断言是逐字段比出来的（见脚本里的 ``CATALOG_BEFORE``）：
    整体比只能说"文件变了"，说不出"只变了 tool"。
    """
    assert dialogs["tool_linked_to_product"] == "acmecli", dialogs["tool_linked_to_product"]
    assert dialogs["catalog_changed_fields"] == ["tool"], (
        f"「导入工具…」改动了 {dialogs['catalog_changed_fields']} —— 只允许动 tool"
    )
    assert dialogs["catalog_models_after"] == ["X100"], dialogs["catalog_models_after"]


def test_view_products_button_is_the_read_only_check(dialogs: dict) -> None:
    """按钮必须叫「检查固件仓库」—— 旧名「同步固件仓库」会让用户以为它会写表。

    改名的原因不是措辞好看：那个按钮**真的**会把仓库里的型号并进
    ``config/products.yaml``。V1.8 起配置表是"支持哪些型号"的唯一权威、
    只由人工编辑 YAML 维护，所以按钮改成只读对比，名字也得跟着改
    （留着旧名 = 界面在说谎）。
    """
    assert "检查固件仓库" in dialogs["view_buttons"], dialogs["view_buttons"]
    assert "同步固件仓库" not in dialogs["view_buttons"], dialogs["view_buttons"]


def test_view_products_does_not_write_the_catalog(dialogs: dict) -> None:
    """点一下「检查固件仓库」，配置表必须**一个字节都不变**（V1.8 硬约束）。

    这是**行为**验证，比 ``test_product_catalog.py`` 里那条源码断言更硬：
    源码断言只能证明"这个函数体里没有 ``save_catalog`` 调用"，
    证明不了"点完之后文件真的没被改写"（副作用可能藏在被调用的别处）。

    判据是 **(内容, mtime_ns) 都没变**，不是只比内容 —— ``save_catalog`` 完全可能
    写出字节相同的文件（它就是"读出来再 dump 回去"），只比内容会漏掉这种写入。

    另外还要证明**处理器真的跑完了**（``view_log`` 里有那行「固件仓库检查」）：
    只断言"文件没变"的话，处理器里抛个 ``NameError`` —— PySide6 会吞掉异常、
    界面表现成"点了没反应" —— 用例照样绿。本机实测踩过这个假绿灯：
    负向验证时把 ``save_catalog`` 塞回去却忘了补 import，处理器当场 NameError，
    用例却"通过"了，差点得出"这条断言没用"的错误结论。
    """
    assert dialogs["view_clicked"] is True, "对话框里找不到「检查固件仓库」按钮"
    assert "【固件仓库检查】" in dialogs["view_log"], (
        "点了按钮却没有输出 —— 处理器可能抛异常被 Qt 吞了（界面表现为'没反应'）："
        + dialogs["view_log"][-400:]
    )
    assert dialogs["view_catalog_unchanged"] is True, "点了只读检查，配置表却被改写了"
    assert dialogs["view_warns"] == [], dialogs["view_warns"]


def test_view_products_lists_every_model_and_says_who_owns_the_table(dialogs: dict) -> None:
    """只读视图要列全配置表里的型号，并把"这张表归谁管"写在明面上。

    提示文案里**不能**再出现"命令行 fwmanager" —— CLI 根本没有维护这张表的命令，
    照那句话去找的人会白翻一遍 `--help`（手册 §3.4 犯过同样的错）。
    """
    # 本场景的配置表只种了 1 个型号（X100），断言与出厂内容无关
    assert dialogs["view_rows"] == 1, dialogs["view_rows"]
    joined = "\n".join(dialogs["view_labels"])
    assert "人工编辑维护" in joined, joined[:300]
    assert "命令行 fwmanager" not in joined, joined[:300]
