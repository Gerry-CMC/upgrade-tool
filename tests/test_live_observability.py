"""执行期可视化的两条实时链路（用户反馈：进度不动 / 事件流不更新 / 计时恒为 0）。

覆盖三处症状：

1. **「已用时间」一直是 0** —— 计时只在状态变化时刷新，长步骤（刷写动辄几分钟）
   里秒数纹丝不动；一次状态变化都没赶上时更是永远停在起点。修法是一个 1 秒的
   定时器，执行开始起表、结束停表。
2. **事件流不更新** —— 状态推进只在 Task 闭环（``task_done``）时发一次信号，
   于是"点了开始升级，界面停在等待中"。修法是 Core 每次转移都回调，Worker 转成
   ``task_progress`` 信号，GUI 逐步重画。
3. **日志页看不到命令与过程输出** —— 远端命令过去只进 Core 的返回值，界面上一条都
   看不到。修法是在 ``RemoteExecutor`` 上加观察点，记录经 Adapter/Runner 补齐
   ``host_id`` / ``device_id`` / ``stage`` 后送到 GUI，按 IP 分桶写日志。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.failure_scenario

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

from PySide6.QtWidgets import QApplication  # noqa: E402

from gui.main import _LOG_COMMAND_RULE, MainWindow  # noqa: E402
from gui.presentation import _TAB_EXECUTION, _TAB_WIZARD  # noqa: E402


def _window() -> MainWindow:
    QApplication.instance() or QApplication([])
    return MainWindow()


# ---------------------------------------------------------------------- #
# 1. 计时器
# ---------------------------------------------------------------------- #
def test_elapsed_timer_makes_progress_text_advance() -> None:
    """执行中每次 tick 都要重算"已用 / 预计剩余"，而不是只在状态变化时算一次。"""
    import time

    w = _window()
    w._run_started_at = time.monotonic() - 65  # 假装已经跑了 65 秒
    w.progress.setRange(0, 10)
    w.progress.setValue(2)
    w._tick_elapsed()
    text = w.progress_label.text()
    assert "已用" in text and "预计剩余" in text, text
    assert "1 分" in text or "65" in text, f"已用时间没有真的走过 65 秒：{text}"


def test_elapsed_timer_stops_itself_once_the_run_ends() -> None:
    """执行结束后计时器必须自己停表，否则会一直空转刷进度文案。"""
    w = _window()
    w._run_started_at = None
    w._start_elapsed_timer()
    assert w._elapsed_timer.isActive()
    w._tick_elapsed()
    assert not w._elapsed_timer.isActive(), "已用时间为 None 时计时器还在跑"


# ---------------------------------------------------------------------- #
# 2. 逐步推进（task_progress）
# ---------------------------------------------------------------------- #
def test_task_progress_updates_the_row_and_the_event_stream() -> None:
    """收到中间态 → 服务器表那一行与逐步事件历史都要更新（不等整台刷完）。

    右侧「状态概览」按设计是**每台一行最新态**（不是流水），所以这里断言的是
    该设备的**步进历史**在累积，以及表格那一行真的动了 —— 那才是"进度在走"。
    """
    w = _window()
    w._clear_exec_observability()
    key = ("h1", "d-1")
    w._on_exec_roster(
        [{"host_id": "h1", "device_id": "d-1", "state": "PENDING", "task_id": "TASK-001"}]
    )
    w._on_task_progress(
        {"host_id": "h1", "device_id": "d-1", "state": "UPGRADING", "task_id": "TASK-001"}
    )
    assert w.execution_server_table.item(0, 5).text() == "刷写中"
    assert [text for _stamp, text in w._exec_events[key]] == ["刷写中"]
    # 同一状态重发不得重复记一条（观察点每次 save_task 都会触发）。
    w._on_task_progress(
        {"host_id": "h1", "device_id": "d-1", "state": "UPGRADING", "task_id": "TASK-001"}
    )
    assert len(w._exec_events[key]) == 1, "同一状态重发被重复写进了事件流"
    # 再推进一次 → 历史加一条。
    w._on_task_progress(
        {"host_id": "h1", "device_id": "d-1", "state": "VERIFYING", "task_id": "TASK-001"}
    )
    assert len(w._exec_events[key]) == 2
    assert w.execution_server_table.item(0, 5).text() == "验证中"


# ---------------------------------------------------------------------- #
# 3. 远端命令 → 日志分桶 + 事件流
# ---------------------------------------------------------------------- #
def test_live_event_lands_in_the_host_bucket_with_its_output() -> None:
    """命令与过程输出都要按 IP 分桶落进日志页，并进「命令与输出」页签。"""
    w = _window()
    w._clear_exec_observability()
    w._host_labels["srv001"] = "10.0.0.11"
    w._on_live_event(
        {
            "stage": "upgrade",
            "stage_label": "刷写固件",
            "host_id": "srv001",
            "device_id": "d-1",
            "task_id": "TASK-001",
            "kind": "POLL",
            "command": "storcli64 /c0 download file=/tmp/fw.bin",
            "return_code": 0,
            "timed_out": False,
            "output": "Status = Success",
        }
    )
    # 分到该主机桶里，而不是「(全局)」
    assert "srv001" in w._log_buckets
    joined = "\n".join(line for _stamp, line in w._log_buckets["srv001"])
    assert "storcli64" in joined, "命令没有进日志"
    assert "Status = Success" in joined, "过程输出没有进日志"
    # 事件流页签
    # 列表最后一条就是刚到的这条（`_clear_exec_observability` 之后只有它）。
    assert w.execution_command_list.count() == 1
    assert "storcli64" in w.execution_command_list.item(0).text()


def test_log_kind_filter_keeps_only_command_lines() -> None:
    """「只看命令与输出」过滤掉配置/汇总类日志，只留命令与它的输出。"""
    w = _window()
    w._clear_exec_observability()
    w._host_labels["srv001"] = "10.0.0.11"
    w._log("[10.0.0.11] 配置加载完成")  # 普通日志行
    w._on_live_event(
        {
            "stage": "discovery",
            "stage_label": "扫描设备",
            "host_id": "srv001",
            "device_id": "d-1",
            "task_id": "TASK-001",
            "kind": "RUN",
            "command": "lspci -nnD",
            "return_code": 0,
            "timed_out": False,
            "output": "3b:00.0 RAID bus controller",
        }
    )
    w.log_kind_combo.setCurrentIndex(1)
    text = w.log_view.toPlainText()
    assert "lspci -nnD" in text
    assert "3b:00.0 RAID bus controller" in text
    assert "配置加载完成" not in text, "过滤没把非命令行滤掉"
    w.log_kind_combo.setCurrentIndex(0)


def test_commands_are_archived_per_task_for_the_detail_pane() -> None:
    """命令按 ``task_id`` 归档：日志页选中命令行时要能翻出整段回显。"""
    w = _window()
    w._clear_exec_observability()
    w._host_labels["srv001"] = "10.0.0.11"
    payload = {
        "stage": "upgrade",
        "stage_label": "刷写固件",
        "host_id": "srv001",
        "device_id": "d-1",
        "task_id": "TASK-001",
        "kind": "POLL",
        "command": "storcli64 /c0 download file=/tmp/fw.bin",
        "return_code": 0,
        "timed_out": False,
        "output": "Status = Success\nFW Package Version = 2.10.0.6",
    }
    w._on_live_event(payload)
    assert len(w._exec_records["TASK-001"]) == 1
    line = next(iter(w._log_command_lines))
    detail = w._log_detail_text(line)
    assert "FW Package Version = 2.10.0.6" in detail, detail


# ---------------------------------------------------------------------- #
# 4. 每条命令的分隔 + 增量过程输出（用户需求：看得到进度、分得清每条命令）
# ---------------------------------------------------------------------- #
def _submit(payload_extra: dict) -> dict:
    base = {
        "stage": "upgrade",
        "stage_label": "刷写固件",
        "host_id": "srv001",
        "device_id": "d-1",
        "task_id": "TASK-001",
        "command": "ps3cli /c1 download file=/tmp/fw.bin ResetNow",
        "return_code": None,
        "timed_out": False,
        "output": None,
    }
    base.update(payload_extra)
    return base


def test_each_command_block_opens_with_a_separator() -> None:
    """每条命令前要有分隔线，且在命令行之前 —— 一屏流水里"这条从哪儿开始"一眼可辨。"""
    w = _window()
    w._clear_exec_observability()
    w._host_labels["srv001"] = "10.0.0.11"
    w._on_live_event(_submit({"kind": "RUN", "return_code": 0, "output": "Status = Success"}))
    lines = [line for _stamp, line in w._log_buckets["srv001"]]
    rule_at = next((i for i, line in enumerate(lines) if _LOG_COMMAND_RULE in line), None)
    cmd_at = next((i for i, line in enumerate(lines) if " · $ " in line), None)
    assert rule_at is not None, "没有打命令分隔线"
    assert cmd_at is not None, "命令行不见了"
    assert rule_at < cmd_at, "分隔线应在命令行之前"


def test_separator_survives_the_command_filter() -> None:
    """分隔线属于命令结构，「只看命令与输出」时不能被滤掉。"""
    w = _window()
    w._clear_exec_observability()
    w._host_labels["srv001"] = "10.0.0.11"
    w._log("[10.0.0.11] 配置加载完成")
    w._on_live_event(_submit({"kind": "SUBMIT"}))
    w.log_kind_combo.setCurrentIndex(1)
    text = w.log_view.toPlainText()
    assert _LOG_COMMAND_RULE in text, "分隔线被命令过滤器滤掉了"
    assert "配置加载完成" not in text
    w.log_kind_combo.setCurrentIndex(0)


def test_tail_progress_streams_under_the_open_command_without_a_new_block() -> None:
    """增量过程输出（TAIL）：滚进上一条"已提交"那段，不重打命令行、不新起分隔/事件。"""
    w = _window()
    w._clear_exec_observability()
    w._host_labels["srv001"] = "10.0.0.11"
    w._on_live_event(_submit({"kind": "SUBMIT"}))  # 开启这一段：分隔 + 命令行
    events_after_submit = w.execution_command_list.count()
    separators_after_submit = sum(
        1 for _s, line in w._log_buckets["srv001"] if _LOG_COMMAND_RULE in line
    )
    w._on_live_event(_submit({"kind": "TAIL", "output": "Flashing 30%\nFlashing 60%"}))
    joined = "\n".join(line for _stamp, line in w._log_buckets["srv001"])
    assert "⋯ Flashing 30%" in joined and "⋯ Flashing 60%" in joined, joined
    # TAIL 不重打命令行（整段只有一条 ``$ ps3cli``）、不多一条分隔线、不新增事件行。
    assert joined.count("$ ps3cli") == 1, "TAIL 重复打了命令行"
    assert sum(1 for _s, line in w._log_buckets["srv001"] if _LOG_COMMAND_RULE in line) == (
        separators_after_submit
    ), "TAIL 不应另起分隔线"
    assert w.execution_command_list.count() == events_after_submit, "TAIL 不该新增命令事件"


# ---------------------------------------------------------------------- #
# 4. 命令回显列表：没人看就不滚动，切回来补一次
# ---------------------------------------------------------------------- #
def _live_payload(host_id: str = "srv001", device_id: str = "d-1") -> dict:
    return {
        "stage": "upgrade",
        "stage_label": "刷写固件",
        "host_id": host_id,
        "device_id": device_id,
        "task_id": "TASK-001",
        "kind": "RUN",
        "command": "storcli64 /c0 download file=/tmp/fw.bin",
        "return_code": 0,
        "timed_out": False,
        "output": "Status = Success",
    }


def test_command_list_scrolls_once_on_return_instead_of_per_command() -> None:
    """列表不可见时不滚动；切回「任务执行」页补**恰好一次**。

    为什么：`scrollToBottom()` 要逼着 `QListView` 重算布局，实测 3.0–4.2 ms/次，
    而批量升级里"每台设备每条命令"都会走到它 —— 64 台设备 320 条命令实测占主线程
    开销的 **60%**，是"多台机器批量升级界面卡顿"的主因（2026-10-28）。
    """
    w = _window()
    w.resize(1200, 800)
    w.show()
    try:
        for index in range(w.tabs.count()):
            if w.tabs.tabText(index) == _TAB_WIZARD:
                w.tabs.setCurrentIndex(index)
        QApplication.processEvents()
        assert not w.execution_command_list.isVisible(), "前置条件不成立：列表当前可见"

        calls: list[int] = []
        w.execution_command_list.scrollToBottom = lambda: calls.append(1)

        for _ in range(5):
            w._on_live_event(_live_payload())
        QApplication.processEvents()

        assert calls == [], f"列表不可见时仍滚动了 {len(calls)} 次（每次约 3 ms）"
        assert w.execution_command_list.count() == 5, "命令一行都不能少"

        for index in range(w.tabs.count()):
            if w.tabs.tabText(index) == _TAB_EXECUTION:
                w.tabs.setCurrentIndex(index)
        QApplication.processEvents()

        assert len(calls) == 1, f"切回执行页应恰好补滚一次，实际 {len(calls)} 次"
    finally:
        w.close()
