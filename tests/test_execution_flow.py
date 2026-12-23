"""『任务执行』页签的四项现场整改（2026-09-24）。

1. **步骤条按真实进度走**：以前建界面时写死 ``set_current(3)``，于是无论 Job
   在扫描、生成计划还是刚点开始，顶部永远停在「执行升级」——五步里四步成了
   纯装饰。现在步骤条由真实事件推进（扫描完 → ②、计划落盘 → ③、传送完 → ④、
   执行中 → ④、出报告 → ⑤），并且**比当前步更远的步骤一律降级回 pending**
   （重复扫描 / 重新生成计划不会留下"未来的勾"）。
2. **产品型号带厂商**：现场按「Linkdata 3260-10i」称呼这些卡，界面只给
   ``3260-10i`` 时对不上厂商给的清单。
3. **升级编排面板可加宽**：上限从固定 760px 改为随视口伸缩（约 80%），
   拖动手柄能真正把它拉宽。
4. **状态标记全中文**：动作列 / 风险 / 回滚路径 / 错误码 / 主机 SSH 状态
   都是英文常量，现场看不懂；且**判定仍按英文原值**（翻译是单边的）。
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

from PySide6.QtWidgets import QApplication

from gui.main import (
    _TAB_EXECUTION,
    MainWindow,
    _action_label,
    _device_type_label,
    _exec_state_label,
    _risk_label,
)


def _app():
    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------------- #
# 1. 步骤条 —— 按真实进度推进
# ---------------------------------------------------------------------- #
def test_execution_stepper_no_longer_starts_pinned_at_upgrade_step() -> None:
    """空态下步骤条不得一见面就高亮「执行升级」。"""
    _app()
    w = MainWindow()
    assert w.execution_stepper.current_index() != 3, (
        "步骤条仍写死在「执行升级」—— 五步里前四步都等于没接线"
    )


def test_execution_stepper_advances_with_real_events() -> None:
    """扫描 → ②、计划 → ③、传送 → ④、执行 → ④、出报告 → ⑤。"""
    _app()
    w = MainWindow()

    w._exec_set_step(0)
    assert w.execution_stepper.current_index() == 0

    w._exec_set_step(1)  # 扫描完成 → 匹配版本
    assert w.execution_stepper.current_index() == 1

    w._exec_set_step(2)  # 计划落盘 → 制定计划
    assert w.execution_stepper.current_index() == 2

    w._exec_set_step(3)  # 传送 / 执行 → 执行升级
    assert w.execution_stepper.current_index() == 3

    w._exec_set_step(4)  # 报告 → 生成报告
    assert w.execution_stepper.current_index() == 4


def test_execution_stepper_never_leaves_future_steps_done() -> None:
    """重跑一轮（回到更早的步）时，更远的步骤必须降级回 pending。

    否则「重新扫描」之后顶部还留着上一次的 ③④ 勾，用户会以为传送/执行
    已经跑过了 —— 而它们其实连计划都还没重新生成。
    """
    _app()
    w = MainWindow()
    w._exec_set_step(4)
    w._exec_set_step(0)
    assert w.execution_stepper._states == ["current", "pending", "pending", "pending", "pending"]


# ---------------------------------------------------------------------- #
# 2. 产品型号 —— 厂商 + 型号
# ---------------------------------------------------------------------- #
def test_product_label_includes_vendor() -> None:
    """「产品型号」列要能读成「Linkdata 3260-10i」。"""
    assert MainWindow._product_label("Linkdata", "3260-10i") == "Linkdata 3260-10i"
    assert MainWindow._product_label("Linkdata", "3260-10i 8G") == "Linkdata 3260-10i 8G"


def test_product_label_does_not_repeat_vendor_already_in_model() -> None:
    """型号串里已经带厂商前缀时不重复（``broadcom MegaRAID 9440-8i``）。"""
    assert (
        MainWindow._product_label("Broadcom", "Broadcom MegaRAID 9440-8i")
        == "Broadcom MegaRAID 9440-8i"
    )
    # 只有厂商（型号读不到）时不得显示成 "Linkdata Linkdata"
    assert MainWindow._product_label("Linkdata", "") == "Linkdata"
    assert MainWindow._product_label("", "3260-10i") == "3260-10i"
    assert MainWindow._product_label("", "") == ""


# ---------------------------------------------------------------------- #
# 3. 升级编排面板 —— 宽度可调、上限随视口
# ---------------------------------------------------------------------- #
def test_execution_right_panel_max_width_scales_with_viewport() -> None:
    """右栏上限不再是固定的 760px，而是随视口放到约 80%。"""
    _app()
    w = MainWindow()
    w.resize(1600, 900)
    w.show()
    w._goto_tab(_TAB_EXECUTION)
    for _ in range(3):
        QApplication.processEvents()
    expect = int(w.execution_splitter.width() * 0.8)
    assert w.execution_right_panel.maximumWidth() >= expect - 40, (
        f"上限 {w.execution_right_panel.maximumWidth()} 仍卡住右栏，"
        f"视口宽 {w.execution_splitter.width()} 时应当能到约 {expect}"
    )


def test_execution_splitter_has_grab_handle() -> None:
    """拖动条必须可见（默认 ``setSizes`` / stretch 是程序改的，用户拖不了）。"""
    _app()
    w = MainWindow()
    assert w.execution_splitter.handleWidth() >= 6


# ---------------------------------------------------------------------- #
# 4. 状态标记 —— 中文
# ---------------------------------------------------------------------- #
def test_action_labels_are_chinese_and_keep_raw_english_for_core() -> None:
    """动作列展示中文，而回写计划仍用英文原值（Core 只认英文）。"""
    assert _action_label("UPGRADE") == "升级"
    assert _action_label("SKIP") == "跳过"
    assert _action_label("BLOCK") == "阻断"
    assert _action_label("NO_MATCH") == "无匹配固件"
    assert _action_label("UNSUPPORTED") == "不支持"


def test_risk_and_type_labels_are_chinese() -> None:
    assert _risk_label("high") == "高"
    assert _risk_label("medium") == "中"
    assert _risk_label("low") == "低"
    # 回滚功能已停用（2026-09-29）：回滚路径不再有中文标签。
    assert _device_type_label("raid") == "RAID"
    assert _device_type_label("hba") == "HBA"


def test_error_code_shown_as_chinese_description() -> None:
    """错误码列显示 §19.3 的中文说明；未知码原样返回，不猜。"""
    from gui.main import _error_code_label

    assert _error_code_label("TOOL_MISSING") == "厂商工具不可用"
    assert _error_code_label("NO_SPACE") == "磁盘空间不足"
    assert _error_code_label("MADE_UP_CODE") == "MADE_UP_CODE"
    assert _error_code_label("") == ""


def test_action_combo_still_hands_core_english_values() -> None:
    """下拉里显示中文，但 ``currentText`` 喂给 Core 的仍是 UPGRADE / SKIP。"""
    _app()
    w = MainWindow()
    combo = w._action_combo("UPGRADE")
    assert [combo.itemText(i) for i in range(combo.count())] == ["升级", "跳过"]
    assert combo.currentData() == "UPGRADE"


def test_device_table_action_column_shows_chinese_but_writes_back_english() -> None:
    """设备页动作列：界面中文，``_collect_table_actions`` 落盘英文。"""
    _app()
    w = MainWindow()
    w._fill_device_table(
        [
            {
                "host_id": "srv001",
                "device_id": "d-1",
                "planned": True,
                "action": "UPGRADE",
                "device_type": "raid",
                "risk_level": "high",
                "rollback_path": "BACKUP_BANK",
                "vendor": "Linkdata",
                "model": "3260-10i",
            },
        ]
    )
    from gui.main import _DEVICE_ACTION_COLUMN

    combo = w.devices_table.cellWidget(0, _DEVICE_ACTION_COLUMN)
    assert combo.currentText() == "升级"
    assert combo.currentData() == "UPGRADE"
    assert w._collect_table_actions() == {("srv001", "d-1"): "UPGRADE"}


def test_hosts_table_ssh_state_is_chinese() -> None:
    """「主机」页的 SSH 状态 / 发现结果本来就是中文词；这里是防回归锁。"""
    from gui.main import _scan_failure_verdict

    ssh_state, outcome = _scan_failure_verdict(
        {"error_code": "SSH_CONNECT_FAILED", "adapter_error_codes": []}
    )
    assert ssh_state == "不可达"
    assert outcome == "连不上 —— 见日志与清单里的地址/账号"


def test_exec_state_label_covers_real_core_states() -> None:
    """Core 真实状态名（含挂起点）都要有中文，且互不撞车。"""
    assert _exec_state_label("SUCCESS") == "升级成功"
    assert _exec_state_label("UPLOADING") == "传送中"
    assert _exec_state_label("REBOOT_PENDING") == "等待重启"
    # 回滚功能已停用（2026-09-29）：回滚各阶段不再有中文名。
    assert _exec_state_label("VERIFYING") == "验证中"


# ---------------------------------------------------------------------- #
# 5. 底部进度：条按逐设备百分比汇总，文案按"已越过 flash 即计入"（现场反馈
#    "刷完第一张还是 0/2"与"进度条一直 0%"先后修过两次）
# ---------------------------------------------------------------------- #
def _flush_row(state: str) -> dict:
    return {"host_id": "srv-003", "device_id": f"d-{state}", "state": state}


def test_progress_counts_devices_that_finished_flashing() -> None:
    """flash 已返回、还在等重启/校验的设备**要计入**文案分子。

    现场口径（2026-09-24）："当第一张卡刷写结束后，并未显示 1/2 完成"。
    原因：分子原先只数**终态**，而一张卡 flash 成功后还要等本机其他设备一起重启、
    再校验版本 —— 那段时间它既不是终态、也没在刷写，于是进度文案一直停在 0/2。

    进度条本身（2026-09-30 改）：按逐设备 ``_exec_percent`` 汇总百分比 ——
    REBOOT_PENDING(80) + UPLOADING(53) 的平均是 66，而不是旧台数口径的 1。
    """
    _app()
    w = MainWindow()
    # 一张已刷完（等待重启），一张还在传送 → 文案应当是 1/2
    w._exec_rows = {
        ("srv-003", "d-1"): _flush_row("REBOOT_PENDING"),
        ("srv-003", "d-2"): _flush_row("UPLOADING"),
    }
    w._refresh_execution_view_from_rows()
    assert w.progress.maximum() == 100
    assert w.progress.value() == (80 + 53) // 2, (
        f"条应停在两台设备百分比的汇总，实际 {w.progress.value()}"
    )
    assert w._progress_counts == (1, 2), "台数口径另存，供标签兜底渲染"
    assert "1/2" in w.progress_label.text()
    assert "已刷写" in w.progress_label.text()


def test_progress_does_not_count_devices_still_before_flash() -> None:
    """还没越过 flash 的（传送中/预检中/等待中）**不计入**文案分子。

    进度条不再钉在 0%：它按逐设备百分比汇总（53+33+0 的平均 = 28），
    但"已刷写"的台数必须仍是 0 —— 两个口径各管各的（2026-09-30）。
    """
    _app()
    w = MainWindow()
    w._exec_rows = {
        ("srv-003", "d-1"): _flush_row("UPLOADING"),  # 53%
        ("srv-003", "d-2"): _flush_row("PREFLIGHT"),  # 早于 flash
        ("srv-003", "d-3"): _flush_row("PENDING"),
    }
    w._refresh_execution_view_from_rows()
    assert w._progress_counts == (0, 3), "未刷完的设备不该计入分子"
    assert "0/3" in w.progress_label.text()
    assert w.progress.value() == (53 + 33 + 0) // 3, (
        f"条应反映各设备当前阶段的汇总，实际 {w.progress.value()}"
    )


def test_progress_counts_verified_and_failed_devices() -> None:
    """校验通过 / 失败同为"已刷写"（都越过了 flash），但成功与失败的**总数**分开。"""
    _app()
    w = MainWindow()
    w._exec_rows = {
        ("srv-003", "d-1"): _flush_row("SUCCESS"),
        ("srv-003", "d-2"): _flush_row("FAILED"),
        ("srv-003", "d-3"): _flush_row("UPGRADING"),  # 已下发、未返回 → 不算
    }
    w._refresh_execution_view_from_rows()
    assert w._progress_counts == (2, 3), "终态两台都算已刷写"
    assert "2/3" in w.progress_label.text()
    assert w.progress.value() == (100 + 100 + 73) // 3


def test_eta_includes_reboot_wait_when_plan_says_restart() -> None:
    """选了「机器重启」→ 预计剩余里必须含重启回环时间（总用时口径）。"""
    from types import SimpleNamespace

    _app()
    w = MainWindow()
    w._run_started_at = 1.0
    # 计划里盖章"要重启"
    w._plan_document = SimpleNamespace(plans=[SimpleNamespace(reboot_after_upgrade=True)])
    assert w._reboot_eta_enabled() is True
    with_reboot = w._reboot_eta_seconds(4, concurrency=2)
    assert with_reboot > 0, "选了重启却把回环时间算成 0"

    # 换成"不重启" → 不应再有这笔开销
    w._plan_document = SimpleNamespace(plans=[SimpleNamespace(reboot_after_upgrade=False)])
    assert w._reboot_eta_enabled() is False
    assert w._reboot_eta_seconds(4, concurrency=2) == 0.0


def test_eta_survives_missing_settings() -> None:
    """没有 ctx（历史 Job 回看）时 ETA 不能崩。"""
    from types import SimpleNamespace

    _app()
    w = MainWindow()
    w._run_started_at = 1.0
    w._ctx = None
    w._plan_document = SimpleNamespace(plans=[SimpleNamespace(reboot_after_upgrade=True)])
    assert w._eta_text(1, 3)  # 不抛即为通过


def test_device_remaining_seconds_counts_down_with_elapsed_in_phase() -> None:
    """刷写阶段的预计剩余按**真实已耗时**下降，不再冻结在"半段"（现场"剩余 15 秒不动"）。

    旧口径对 UPGRADING 恒返回 ``0.5*flash + verify``（一个与时间无关的常数），
    于是整段刷写里 raw ETA 冻结，再被 :meth:`_countdown_eta` 削到 10% 锚点后卡住。
    新口径传入 ``elapsed_in_phase`` 后，剩余应随已耗时单调下降，超时后停在
    当前阶段的 15% + 未来阶段（不归 0）。
    """
    from firmware_manager.estimates import DeviceEstimate

    est = DeviceEstimate(preflight=75, backup=45, upload=30, flash=180, verify=60)
    at_start = MainWindow._device_remaining_seconds("UPGRADING", est, 0.0)
    halfway = MainWindow._device_remaining_seconds("UPGRADING", est, 90.0)
    at_end = MainWindow._device_remaining_seconds("UPGRADING", est, 180.0)
    overdue = MainWindow._device_remaining_seconds("UPGRADING", est, 300.0)

    # 随已耗时单调下降（这正是"动起来"的关键）。
    assert at_start > halfway > at_end
    # 起点按整段刷写 + 校验计；走一半恰好剩半段 + 校验。
    assert at_start == 180 + 60
    assert halfway == 90 + 60
    # 超时后不再下降，停在 flash 的 15% + verify（不归 0、也不跑飞）。
    assert at_end == overdue == 180 * 0.15 + 60


def test_device_remaining_seconds_pre_flash_phases_unchanged() -> None:
    """预检/锁这类短阶段保持旧口径，不受已耗时扰动（避免刚跨状态时 ETA 上跳）。"""
    from firmware_manager.estimates import DeviceEstimate

    est = DeviceEstimate(preflight=75, backup=45, upload=30, flash=180, verify=60)
    # DEVICE_LOCK_ACQUIRE：仍为 0.5*preflight + 其余整段，与 elapsed 无关。
    assert (
        MainWindow._device_remaining_seconds("DEVICE_LOCK_ACQUIRE", est, 0.0)
        == 0.5 * 75 + 45 + 30 + 180 + 60
    )
    assert (
        MainWindow._device_remaining_seconds("DEVICE_LOCK_ACQUIRE", est, 999.0)
        == 0.5 * 75 + 45 + 30 + 180 + 60
    )


def _quiet_window():
    """构造一个绕开库/日志副作用的窗口（只测步骤条口径）。"""
    w = MainWindow()
    w._ctx = None
    w._refresh_log_jobs = lambda: None  # type: ignore[method-assign]
    w._refresh_dashboard = lambda: None  # type: ignore[method-assign]
    return w


def test_upgrade_done_advances_stepper_to_report_step_when_reports_exist() -> None:
    """一键升级**自带出报告** → 步骤条必须推进到 ⑤「生成报告」。

    现场（2026-10-03）：报告其实已经生成（``finalize_job(render_reports=True)``
    把 ``summary.csv/json/html`` 落进 ``reports/<JOB_ID>/``），但步骤条恒停在
    ④「执行升级」，用户因此以为"一键升级不含报告 / 界面停在执行升级步骤"。

    负向验证：把 ``_exec_set_step(4 if payload.get("reports") else 3)`` 改回
    裸 ``_exec_set_step(3)`` → 本用例立刻红。
    """
    _app()
    w = _quiet_window()
    w._on_upgrade_done({"ok": True, "reports": ["reports/JOB-1/summary.html"], "tasks": []})
    assert w.execution_stepper.current_index() == 4, "报告已生成，步骤条却停在「执行升级」"


def test_upgrade_done_stays_at_execution_step_without_reports() -> None:
    """演练（``dry_run``）不产出报告 → 仍停在 ④，此时第 ⑤ 步确实还没发生。"""
    _app()
    w = _quiet_window()
    w._on_upgrade_done({"ok": True, "reports": [], "tasks": []})
    assert w.execution_stepper.current_index() == 3
