"""AC 完全掉电等待期的**可观测性**（2026-10-23 用户口径；GUI 侧零 Core 改动）。

现场问题：固件声明 ``ac_power_cycle_required``、第 2 步选了「重启」时，平台**不下发任何
重启/冷启动命令**，只等现场拔电；而『任务执行』页状态列那时显示的是「重启中」——
与事实相反（会让人坐在工位等一个永远不会来的重启），且等待过程完全不可见。

等拔电与等回环是**两段不同额**的预算（2026-10-27）：默认 60 分钟 / 15 分钟。

本文件钉两件事：

1. **文案分流**：本机按 AC 走时，重启三态显示「等待AC掉电」；其余机器仍是「重启中」；
2. **等待可见**：状态列 tooltip 说清"平台不下发命令 + 两段预算"，底部指标位每秒显示
   「已等待」——**刻意不显示剩余**，理由见 ``gui.presentation._ac_power_off_elapsed_text``。

负向口径：把 ``_exec_state_label`` 的 ``ac_power_off`` 关键字去掉，或让 ``_ac_power_cycle_host_ids``
恒返回空集，下面第一组与窗口组用例立刻红。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

from gui.presentation import (
    _AC_BOOT_LABEL,
    _AC_WAIT_LABEL,
    _ac_power_off_elapsed_text,
    _ac_power_off_wait_hint,
    _exec_state_label,
)


def _ac_entry(host_id: str, *, ac: bool) -> SimpleNamespace:
    """计划条目替身：``host_ac_power_cycle_hosts`` 只读 action / host_id / ac 三个字段。"""
    from firmware_manager.constants import PlanAction

    return SimpleNamespace(
        action=PlanAction.UPGRADE,
        host_id=host_id,
        ac_power_cycle_after_upgrade=ac,
    )


def _row(host: str = "h1", device: str = "d-1", state: str = "PENDING") -> dict:
    return {
        "task_id": f"TASK-{device}",
        "job_id": "JOB-1",
        "host_id": host,
        "device_id": device,
        "state": state,
        "final_state": state,
        "error_code": "",
        "error_message": "",
    }


@pytest.fixture()
def window():
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    win = MainWindow()
    win._warns = []
    win._warn = lambda message: win._warns.append(str(message))  # type: ignore[method-assign]
    win._preload_worker_imports = lambda: None  # type: ignore[method-assign]
    yield win
    timer = getattr(win, "_exec_refresh_timer", None)
    if timer is not None:
        timer.stop()


# ---------------------------------------------------------------------- #
# 纯文案层（可脱离 Qt 单测）
# ---------------------------------------------------------------------- #
def test_ac_wait_states_split_into_pull_power_and_wait_for_boot() -> None:
    """AC 主机的重启三态**分两段**说：等拔电 / 等系统启动；不带判据时逐字保持旧行为。

    2026-10-24 现场（JOB-20261024T010313）：三态共用一个「等待AC掉电」，现场拔完电
    只看到一个持续增长的秒表，无从知道工具是否已看见掉电、该不该上电。
    """
    for state in ("REBOOTING", "WAIT_REBOOT", "RECONNECT"):
        assert _exec_state_label(state) == "重启中", "非 AC 主机的既有文案不许变"
    assert _exec_state_label("REBOOTING", ac_power_off=True) == _AC_WAIT_LABEL == "等待AC掉电"
    assert _exec_state_label("WAIT_REBOOT", ac_power_off=True) == _AC_BOOT_LABEL
    assert _exec_state_label("RECONNECT", ac_power_off=True) == _AC_BOOT_LABEL
    assert "系统启动" in _AC_BOOT_LABEL, "第二段要直说在等系统起来，不是继续等拔电"
    # AC 判据**只**管重启三态：不能把已经进到验证/等待重启的机器也说成在等拔电。
    assert _exec_state_label("VERIFYING", ac_power_off=True) == "验证中"
    assert _exec_state_label("REBOOT_PENDING", ac_power_off=True) == "等待重启"


def test_ac_wait_hint_says_no_command_and_two_budgets() -> None:
    """tooltip 必须一次说清：平台不下发命令 + **两段不同额**的独立预算。

    只报“最长 15 分钟”会让人以为拨完电也只有 15 分钟可用；只报 60 分钟又会让现场
    以为回环等待也被放宽了（2026-10-27 用户口径：检测到掉电后逻辑不变）。
    """
    hint = _ac_power_off_wait_hint(3600, 900)
    assert "不下发任何重启/冷启动命令" in hint
    assert "拔掉/切断主机全部 AC 输入" in hint
    assert "60 分钟（3600 秒）" in hint, "等拔电预算要给人话，也要给配置原值便于对账"
    assert "15 分钟（900 秒）" in hint, "等回环预算仍是 reboot_timeout，不得跟着变大"
    assert "重新起算满额" in hint
    assert "75 分钟" in hint, "最坏总时长 = 60 + 15 分钟要写出来"


def test_elapsed_text_shows_waited_and_budget_never_remaining() -> None:
    """「已等待」是界面能诚实回答的那部分；**绝不给剩余**（第二段预算起点界面看不到）。"""
    text = _ac_power_off_elapsed_text(192, 3600, 900)
    assert "已等待 3 分 12 秒" in text
    assert "60 分钟" in text
    assert "剩余" not in text and "倒计时" not in text
    assert _ac_power_off_elapsed_text(192, 3600, 900, hosts=3).startswith("3 台主机")


def test_elapsed_text_names_the_segment_and_its_own_budget() -> None:
    """秒表要说明“现在等的是哪一段”及**那一段自己的上限** —— 两段预算不同额。

    负向：两个 ``down`` / ``booting`` 分支都去掉，现场就再也分不清“还没拔电”与
    “已拔电、正在等系统起来”这两种完全不同的处置；只报一个上限则会拿错尺子量。
    """
    down = _ac_power_off_elapsed_text(192, 3600, 900, down=1)
    assert down.startswith("等拔电："), down
    assert "已等待 3 分 12 秒" in down and "等拔电上限 60 分钟" in down
    assert "15 分钟" not in down, "等拔电那一段不该报回环上限"

    boot = _ac_power_off_elapsed_text(192, 3600, 900, booting=1)
    assert boot.startswith("已确认断电，等系统启动："), boot
    assert "等启动上限 15 分钟" in boot
    assert "60 分钟" not in boot, "已确认断电后不该再报等拔电上限"

    mixed = _ac_power_off_elapsed_text(192, 3600, 900, hosts=3, down=2, booting=1)
    assert mixed.startswith("3 台主机 · 等拔电 2 / 等启动 1，最早已等待"), mixed
    assert "等拔电上限 60 分钟" in mixed and "等启动上限 15 分钟" in mixed


# ---------------------------------------------------------------------- #
# 窗口级：状态列 / tooltip / 底部指标位
# ---------------------------------------------------------------------- #
def test_status_column_says_waiting_ac_only_on_the_ac_host(window) -> None:
    """只有计划里声明 AC 的那台机器换文案；另一台仍是「重启中」。"""
    window._plan_document = SimpleNamespace(
        plans=[_ac_entry("h1", ac=True), _ac_entry("h2", ac=False)]
    )
    window._on_exec_roster([_row(host="h1"), _row(host="h2", device="d-2")])
    window._on_task_progress(_row(host="h1", state="REBOOTING"))
    window._on_task_progress(_row(host="h2", device="d-2", state="REBOOTING"))

    table = window.execution_server_table
    assert table.item(0, 5).text() == _AC_WAIT_LABEL, "AC 主机还在显示「重启中」"
    assert table.item(1, 5).text() == "重启中", "非 AC 主机被误改"


def test_power_off_seen_switches_the_status_to_waiting_for_boot(window) -> None:
    """Core 把状态推进到 ``WAIT_REBOOT``（已确认断电）后，文案必须跟着换挡。"""
    window._plan_document = SimpleNamespace(plans=[_ac_entry("h1", ac=True)])
    window._on_exec_roster([_row(host="h1")])
    window._on_task_progress(_row(host="h1", state="REBOOTING"))
    assert window.execution_server_table.item(0, 5).text() == _AC_WAIT_LABEL

    window._on_task_progress(_row(host="h1", state="WAIT_REBOOT"))
    assert window.execution_server_table.item(0, 5).text() == _AC_BOOT_LABEL, (
        "断电已确认，却还在让现场「等拔电」"
    )


def test_sibling_cards_follow_the_host_phase_not_a_hardcoded_reboot(window) -> None:
    """同机兄弟卡要跟上**当前那一段**：还在等拔电时别显示成已断电，反之亦然。

    负向：把 ``_reboot_state_overrides`` 里按主机取阶段的写法改回硬编 ``"REBOOTING"``，
    第二段断言立刻红 —— 现场会看到"这台在等拔电、那台已断电"的自相矛盾两行。
    """
    window._plan_document = SimpleNamespace(plans=[_ac_entry("h1", ac=True)])
    window._on_exec_roster([_row(host="h1"), _row(host="h1", device="d-2")])
    window._on_task_progress(_row(host="h1", state="REBOOTING"))
    window._on_task_progress(_row(host="h1", device="d-2", state="REBOOT_PENDING"))

    table = window.execution_server_table
    assert table.item(0, 5).text() == _AC_WAIT_LABEL
    assert table.item(1, 5).text() == _AC_WAIT_LABEL, "同机兄弟卡没跟上同一文案"

    # 主机进入第二段（已确认断电）→ 兄弟卡必须一起换挡，不能停在"等拔电"。
    window._on_task_progress(_row(host="h1", state="WAIT_REBOOT"))
    assert table.item(0, 5).text() == _AC_BOOT_LABEL
    # 兄弟卡不随这一条进度信号重画（它是按需 / 去抖刷新的）——这里显式重画它，
    # 断言"重画时算出来的展示态"跟上了主机当前那一段。
    assert window._refresh_execution_row(("h1", "d-2")) is True
    assert table.item(1, 5).text() == _AC_BOOT_LABEL, "兄弟卡没跟上“已断电”那一段"


def test_ac_status_tooltip_carries_the_wait_breakdown(window) -> None:
    """状态列 tooltip 就是“等拔电 60 分钟 / 等回环 15 分钟”的落点之一。"""
    window._plan_document = SimpleNamespace(plans=[_ac_entry("h1", ac=True)])
    window._on_exec_roster([_row(host="h1")])
    window._on_task_progress(_row(host="h1", state="WAIT_REBOOT"))

    tip = window.execution_server_table.item(0, 5).toolTip()
    assert "60 分钟（3600 秒）" in tip
    assert "15 分钟（900 秒）" in tip
    assert "不下发任何重启/冷启动命令" in tip


def test_bottom_strip_shows_the_segment_and_resets_when_idle(window) -> None:
    """底部「AC掉电等待」：**分段**显示已等待；没有 AC 等待 → 回到占位「—」。"""
    window._plan_document = SimpleNamespace(plans=[_ac_entry("h1", ac=True)])
    window._on_exec_roster([_row(host="h1")])
    window._on_task_progress(_row(host="h1", state="REBOOTING"))

    assert window._ac_wait_hosts(), "判据没认出 h1 正在等拔电"
    window._refresh_ac_wait_strip()
    text = window.exec_ac_wait_label.text()
    assert text.startswith("等拔电：已等待") and "等拔电上限 60 分钟" in text
    assert "剩余" not in text
    assert "60 分钟（3600 秒）" in window.exec_ac_wait_label.toolTip()

    # 观测到断电 → 状态换挡，指标位必须改说"等系统启动"（新一段重新起算，上限也变小）。
    window._on_task_progress(_row(host="h1", state="WAIT_REBOOT"))
    window._refresh_ac_wait_strip()
    assert window.exec_ac_wait_label.text().startswith("已确认断电，等系统启动：")
    assert "等启动上限 15 分钟" in window.exec_ac_wait_label.text()

    # 状态离开重启三态（机器回来了）→ 指标位必须归零，不能停在旧秒数上。
    window._on_task_progress(_row(host="h1", state="VERIFYING"))
    assert window._ac_wait_hosts() == {}
    window._refresh_ac_wait_strip()
    assert window.exec_ac_wait_label.text() == "—"


def test_non_ac_plan_keeps_reboot_wording_and_idle_strip(window) -> None:
    """没有 AC 条目：文案与指标位都回到既有行为（这次改动的"零影响"边界）。"""
    window._plan_document = SimpleNamespace(plans=[_ac_entry("h1", ac=False)])
    window._on_exec_roster([_row(host="h1")])
    window._on_task_progress(_row(host="h1", state="WAIT_REBOOT"))

    assert window.execution_server_table.item(0, 5).text() == "重启中"
    assert window._ac_wait_hosts() == {}
    window._refresh_ac_wait_strip()
    assert window.exec_ac_wait_label.text() == "—"


def test_missing_plan_fields_fall_back_to_reboot_wording(window) -> None:
    """计划对象缺字段（测试替身 / 历史快照）时按"没有 AC 主机"处理，绝不凭空断言。"""
    window._plan_document = SimpleNamespace(plans=[SimpleNamespace(reboot_after_upgrade=True)])
    assert window._ac_power_cycle_host_ids() == set()
    window._on_exec_roster([_row(host="h1")])
    window._on_task_progress(_row(host="h1", state="WAIT_REBOOT"))
    assert window.execution_server_table.item(0, 5).text() == "重启中"


def test_stopping_the_clock_clears_the_strip_even_if_state_still_says_waiting(window) -> None:
    """收口时最后一帧常仍停在 ``WAIT_REBOOT``（超时 / 取消都走这条）——秒表停了指标位必须归零。

    负向：把 ``_stop_elapsed_timer`` 里那次 ``_refresh_ac_wait_strip(idle=True)`` 删掉，
    这一条立刻红：界面会继续显示"已等待 N 分"，让人以为工具还在等现场拔电。
    """
    window._plan_document = SimpleNamespace(plans=[_ac_entry("h1", ac=True)])
    window._on_exec_roster([_row(host="h1")])
    window._on_task_progress(_row(host="h1", state="WAIT_REBOOT"))
    window._refresh_ac_wait_strip()
    assert "已等待" in window.exec_ac_wait_label.text()

    window._stop_elapsed_timer()  # 与 _on_upgrade_done 收口同一条路径
    assert window.exec_ac_wait_label.text() == "—", "秒表停了，指标位却还留着「已等待」"
