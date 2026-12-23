"""现场 6 项反馈对应的展示层修复（ETA / 重启态一致性 / 待人工处置计数 / 日志原因与搜索）。

逐条对应（2026-09-24 现场反馈）：

1. **进度时间统计异常**：3/3 已刷写那一刻 ``total - finished`` 已经是 0，
   而机器还要重启、OS 起来后还要重连 + 重发现 + 校验版本 ——
   旧口径会显示「预计剩余 0 秒」并一直不动。→ ``_pending_tail_hosts`` /
   ``_tail_eta_seconds``。
2. **同机多卡重启状态不一致**：Core 的 FSM 是逐 Task 的，只有首条 Task 走在
   重启链路里，兄弟卡仍挂在 ``REBOOT_PENDING``，界面就出现"一张重启中、一张等待重启"。
   → ``_reboot_state_overrides``。
3. **Dashboard「待人工处置」恒为 0**：旧实现数的是界面那张清单表的行数，
   而信号驱动的执行链路从不填它。→ 改按库口径 / 内存态口径重算。
4. **日志里没有失败的具体原因**：传输层给的 ``error`` 从未进日志。→
   ``_failure_reason_lines`` / ``_task_failure_lines``。
5. **日志页没有关键字搜索**：→ ``gui.widgets.fuzzy_match`` 等纯函数 + 搜索框接线。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.failure_scenario

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")


def _ensure_app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture
def window():
    """真窗口（与 ``test_execution_view`` 同法）：无头 Linux 上由子进程测试兜底。"""
    from gui.main import MainWindow

    _ensure_app()
    return MainWindow()


# ================================================================== #
# 1. 进度 ETA：已全部刷写但还在等重启/校验时，不能显示"剩余 0 秒"
# ================================================================== #
def test_pending_tail_hosts_counts_flashed_but_unsettled_hosts(window) -> None:
    """已越过 flash、尚未收口的设备 → 按**主机**去重计数（不是按设备）。"""
    devices = [
        {"host_id": "srv-003", "device_id": "d-1", "state": "WAIT_REBOOT"},
        {"host_id": "srv-003", "device_id": "d-2", "state": "REBOOT_PENDING"},
        {"host_id": "srv-004", "device_id": "d-3", "state": "VERIFYING"},
        {"host_id": "srv-004", "device_id": "d-4", "state": "SUCCESS"},  # 已收口，不算
        {"host_id": "srv-005", "device_id": "d-5", "state": "UPLOADING"},  # 未过 flash，不算
    ]
    assert window._pending_tail_hosts(devices) == 2


def test_eta_is_not_zero_when_everything_is_flashed_but_reboot_pending(window) -> None:
    """**核心回归**：3/3 已刷写、机器正在重启 → 「预计剩余」必须非 0。"""
    window._run_started_at = time.monotonic() - 368  # 现场截图的"已用 6 分 8 秒"
    window._plan_document = SimpleNamespace(plans=[SimpleNamespace(reboot_after_upgrade=True)])

    text = window._eta_text(3, 3, started_states=0, tail_hosts=1)

    assert "已用" in text and "预计剩余" in text
    assert "预计剩余 0 秒" not in text, "重启+校验还没做完，剩余时间不该是 0"


def test_eta_tail_is_zero_without_pending_hosts(window) -> None:
    """没有待收口的主机时，剩余时间就该是 0（别把 0 秒一刀切成"永远有剩余"）。"""
    window._run_started_at = time.monotonic() - 100
    window._plan_document = SimpleNamespace(plans=[SimpleNamespace(reboot_after_upgrade=True)])

    assert "预计剩余 0 秒" in window._eta_text(3, 3, started_states=0, tail_hosts=0)


def test_elapsed_tick_keeps_the_same_eta_basis(window) -> None:
    """**连带回归**：每秒刷新的计时器不得把"还剩多久"覆盖回 0 秒。

    计时器以前只按 ``progress.value()`` 重算，``tail_hosts`` 会丢 ——
    于是刚算出的"还剩 10 分钟"会被下一秒的 tick 冲掉（现场看到的就是 0 秒）。
    """
    window._run_started_at = time.monotonic() - 368
    window._plan_document = SimpleNamespace(plans=[SimpleNamespace(reboot_after_upgrade=True)])
    # 3/3 已刷写，本机两张卡都卡在重启（正是现场截图那一刻）
    window._exec_rows = {
        ("srv-003", "d-1"): {
            "host_id": "srv-003",
            "device_id": "d-1",
            "state": "WAIT_REBOOT",
            "final_state": "",
        },
        ("srv-003", "d-2"): {
            "host_id": "srv-003",
            "device_id": "d-2",
            "state": "REBOOT_PENDING",
            "final_state": "",
        },
        ("srv-004", "d-3"): {
            "host_id": "srv-004",
            "device_id": "d-3",
            "state": "SUCCESS",
            "final_state": "SUCCESS",
        },
    }
    window._refresh_execution_view_from_rows()

    before = window.progress_label.text()
    window._tick_elapsed()  # 模拟计时器的一次心跳
    after = window.progress_label.text()

    assert "3/3 已刷写" in before
    assert "预计剩余 0 秒" not in before
    assert "预计剩余 0 秒" not in after, "计时器心跳后口径必须保持一致"
    assert "预计剩余" in after


def test_eta_tail_skipped_when_batch_does_not_reboot(window) -> None:
    """本批次选了「不重启」→ 尾段只剩"校验"那点时间，**绝不含**重启回环。"""
    window._run_started_at = time.monotonic() - 100

    window._plan_document = SimpleNamespace(plans=[SimpleNamespace(reboot_after_upgrade=False)])
    no_reboot = window._tail_eta_seconds(1, concurrency=10)

    window._plan_document = SimpleNamespace(plans=[SimpleNamespace(reboot_after_upgrade=True)])
    with_reboot = window._tail_eta_seconds(1, concurrency=10)

    assert no_reboot > 0, "重启后还有重连+重发现+校验要等，尾段不该是 0"
    assert with_reboot > no_reboot, "选了重启就必须把等回环的时间算进去"


# ================================================================== #
# 2. 同机重启一致性
# ================================================================== #
def test_same_host_siblings_show_rebooting(window) -> None:
    """本机首条 Task 已进入重启链路 → 兄弟卡不再显示「等待重启」。"""
    from gui.main import MainWindow

    devices = [
        {"host_id": "srv-003", "device_id": "d-1", "state": "WAIT_REBOOT"},
        {"host_id": "srv-003", "device_id": "d-2", "state": "REBOOT_PENDING"},
        {"host_id": "srv-004", "device_id": "d-3", "state": "REBOOT_PENDING"},
    ]
    overrides = MainWindow._reboot_state_overrides(devices)

    # 覆盖成**本机当前那一段**（d-1 已进 WAIT_REBOOT，就跟着进 WAIT_REBOOT；两态在非 AC
    # 主机上都显示「重启中」）—— 硬编 "REBOOTING" 会让 AC 主机已确认断电后，兄弟卡仍在
    # 喊「等待AC掉电」（2026-10-24 现场 JOB-20261024T010313）。
    assert overrides == {"d-2": "WAIT_REBOOT"}, "只覆盖同机、且本机重启已下发的兄弟卡"
    assert "d-1" not in overrides, "已在重启链路里的设备不需要覆盖"
    assert "d-3" not in overrides, "别的机器全在等待重启时，重启还没下发"


def test_reboot_issued_evidence_includes_post_reboot_stages(window) -> None:
    """首条 Task 已走到验证阶段（重启之后才可能到达）→ 兄弟卡同样按「重启中」显示。"""
    from gui.main import MainWindow

    devices = [
        {"host_id": "srv-003", "device_id": "d-1", "state": "VERIFYING"},
        {"host_id": "srv-003", "device_id": "d-2", "state": "REBOOT_PENDING"},
    ]
    assert MainWindow._reboot_state_overrides(devices) == {"d-2": "REBOOTING"}


def test_no_override_when_host_has_failure(window) -> None:
    """本机有失败设备时 Core 会**跳过重启** —— 这时不能把兄弟卡说成"重启中"。"""
    from gui.main import MainWindow

    devices = [
        {"host_id": "srv-003", "device_id": "d-1", "state": "BLOCKED"},
        {"host_id": "srv-003", "device_id": "d-2", "state": "REBOOT_PENDING"},
    ]
    assert MainWindow._reboot_state_overrides(devices) == {}


def test_execution_view_renders_rebooting_for_both_cards(window) -> None:
    """整条渲染链：同机两张卡都显示「重启中」（现场口径）。"""
    payload = {
        "devices_total": 2,
        "devices": [
            {"host_id": "srv-003", "device_id": "d-1", "state": "WAIT_REBOOT"},
            {"host_id": "srv-003", "device_id": "d-2", "state": "REBOOT_PENDING"},
        ],
    }
    window._refresh_execution_view(payload)

    states = [
        window.execution_server_table.item(row, 5).text()
        for row in range(window.execution_server_table.rowCount())
    ]
    assert states == ["重启中", "重启中"]


# ================================================================== #
# 3. 待人工处置计数（库口径 / 内存口径）
# ================================================================== #
class _FakeRepo:
    def __init__(self, tasks) -> None:
        self._tasks = list(tasks)

    def tasks_of_job(self, job_id):
        return [task for task in self._tasks if task.job_id == job_id]

    def all_devices(self):
        return []

    def count_devices(self):
        return 0

    def list_jobs(self, *, limit: int = 50):
        return []


def _task(**kwargs):
    from firmware_manager.core.models.task import UpgradeTask

    base = {
        "task_id": "TASK-001",
        "job_id": "JOB-20260924T065757-GERRY-PC-001",
        "host_id": "srv-003",
        "device_id": "d-0000_81_00_0",
    }
    base.update(kwargs)
    return UpgradeTask(**base)


def test_manual_entries_from_db_counts_rollback_no_artifact(window) -> None:
    """**核心回归**：日志打了"转人工介入"（``ROLLBACK_NO_ARTIFACT``）→ 计数必须是 1。"""
    from firmware_manager.constants import FinalState

    task = _task().model_copy(
        update={"final_state": FinalState.FAILED, "error_code": "ROLLBACK_NO_ARTIFACT"}
    )
    window._ctx = SimpleNamespace(repo=_FakeRepo([task]))
    window._current_job_id = "JOB-20260924T065757-GERRY-PC-001"

    items = window._manual_entries_for_job(window._current_job_id)

    assert len(items) == 1
    assert items[0]["error_code"] == "ROLLBACK_NO_ARTIFACT"
    # 回滚功能已停用：不再给 `fwmanager rollback` 建议，落到通用兜底命令。
    assert items[0]["next_command"].startswith("fwmanager job show")


def test_manual_entries_ignore_plain_failures(window) -> None:
    """普通失败（如 ``BLOCKED`` 预检未过）不算"待人工处置" —— 口径不能无限放大。"""
    from firmware_manager.constants import FinalState

    task = _task().model_copy(
        update={"final_state": FinalState.BLOCKED, "error_code": "PRECHECK_FAILED"}
    )
    window._ctx = SimpleNamespace(repo=_FakeRepo([task]))

    assert window._manual_entries_for_job("JOB-20260924T065757-GERRY-PC-001") == []


def test_manual_entries_from_exec_rows_works_during_run(window) -> None:
    """执行期（不读库）也能列出待人工处置设备。"""
    window._current_job_id = "JOB-20260924T065757-GERRY-PC-001"
    window._exec_rows = {
        ("srv-003", "d-0000_81_00_0"): {
            "host_id": "srv-003",
            "device_id": "d-0000_81_00_0",
            "state": "FAILED",
            "final_state": "FAILED",
            "error_code": "ROLLBACK_NO_ARTIFACT",
        }
    }

    items = window._manual_entries_from_exec_rows()
    assert [item["error_code"] for item in items] == ["ROLLBACK_NO_ARTIFACT"]


def test_manual_scope_prefers_current_job(window) -> None:
    """统计范围优先当前 Job，其次最新一个 —— "待人工处置"必须有明确的范围。"""
    jobs = [SimpleNamespace(job_id="JOB-B"), SimpleNamespace(job_id="JOB-A")]
    window._current_job_id = "JOB-A"
    assert window._manual_scope_job(jobs) == "JOB-A"
    window._current_job_id = "JOB-NOT-IN-LIST"
    assert window._manual_scope_job(jobs) == "JOB-B"
    assert window._manual_scope_job([]) is None


def test_dashboard_manual_stat_uses_db_count(window) -> None:
    """Dashboard 的「待人工处置」卡片必须显示库口径的数字（旧实现恒为 0）。"""
    from firmware_manager.config import Settings

    task = _task().model_copy(
        update={"final_state": "FAILED", "error_code": "ROLLBACK_NO_ARTIFACT"}
    )
    job = SimpleNamespace(
        job_id="JOB-20260924T065757-GERRY-PC-001",
        status=SimpleNamespace(value="FAILED"),
        created_at=datetime.now(timezone.utc),
        host_ids=["srv-003"],
    )
    window._ctx = SimpleNamespace(
        repo=_FakeRepo([task]),
        settings=Settings(),
        inventory=lambda path: SimpleNamespace(hosts=[]),
    )
    window._ctx.repo.list_jobs = lambda limit=200: [job]
    window._current_job_id = job.job_id

    window._refresh_dashboard()

    assert window.stat_labels["manual"].text() == "1"
    assert window.manual_table.rowCount() == 1


# ================================================================== #
# 4. 失败原因进日志
# ================================================================== #
def test_failure_reason_lines_for_nonzero_exit() -> None:
    """非零退出码 + 传输层原因 → 原因行 + 输出末尾。"""
    from gui.main import MainWindow

    lines = MainWindow._failure_reason_lines(
        {
            "return_code": 1,
            "timed_out": False,
            "error": "ps3cli 返回非零：固件镜像校验失败",
            "output": "line1\nline2\nline3\nline4\n",
        }
    )
    assert lines[0] == "失败原因：ps3cli 返回非零：固件镜像校验失败"
    assert "line2" in lines[1] and "line1" not in lines[1], "只取输出末尾三行"


def test_failure_reason_lines_for_timeout() -> None:
    """超时且没有 error 时，也要说清"为什么"（而不是只给一个退出码）。"""
    from gui.main import MainWindow

    lines = MainWindow._failure_reason_lines({"timed_out": True, "return_code": None})
    assert lines and "超时" in lines[0]


def test_failure_reason_lines_empty_for_success() -> None:
    """成功命令不产生任何"失败原因"行（否则日志会被噪音淹没）。"""
    from gui.main import MainWindow

    assert MainWindow._failure_reason_lines({"return_code": 0, "output": "ok"}) == []
    assert MainWindow._failure_reason_lines({"return_code": None}) == []


def test_task_failure_lines_include_next_command() -> None:
    """失败闭环要给出"敲哪条命令"（§29 一跳信息）。"""
    from gui.main import MainWindow

    window = MainWindow()
    window._current_job_id = "JOB-20260924T065757-GERRY-PC-001"
    lines = window._task_failure_lines(
        {
            "host_id": "srv-003",
            "device_id": "d-0000_81_00_0",
            "state": "FAILED",
            "final_state": "FAILED",
            "error_code": "ROLLBACK_NO_ARTIFACT",
            "error_message": "拒绝自动回滚：已达自动回滚上限",
            "rollback_artifact": "/repo/running_fw.bin",
        }
    )
    joined = "\n".join(lines)
    assert "失败原因" in joined
    assert "拒绝自动回滚" in joined
    # 回滚功能已停用：建议命令落到通用兜底（不再有 fwmanager rollback）。
    assert "建议命令" in joined and "fwmanager job show" in joined


# ================================================================== #
# 5. 日志关键字定位跳转（保留原文）+ 高亮
# ================================================================== #
def test_fuzzy_match_finds_subsequence() -> None:
    """模糊 = 字符按序出现即命中（不要求连续）。"""
    from gui.widgets import fuzzy_match

    hit, positions = fuzzy_match("等待重启中", "重启中")
    assert hit and positions == [2, 3, 4]

    hit, positions = fuzzy_match("return_code = -1", "rc")
    assert hit and positions == [0, 7]

    assert fuzzy_match("abc", "xyz")[0] is False
    assert fuzzy_match("abc", "")[0] is True


def test_fuzzy_match_is_case_insensitive() -> None:
    from gui.widgets import fuzzy_match

    assert fuzzy_match("SSH_CONNECT_FAILED", "ssh_connect")[0] is True


def test_parse_search_tokens_splits_and_dedupes() -> None:
    from gui.widgets import parse_search_tokens

    assert parse_search_tokens("  重启   超时 重启 ") == ["重启", "超时"]
    assert parse_search_tokens("") == []


def test_log_line_matches_requires_all_tokens() -> None:
    """多关键字取 AND：只命中一个不算。"""
    from gui.widgets import log_line_matches

    line = "重启后 900s 内主机未恢复（重启超时 / REBOOT_TIMEOUT）"
    assert log_line_matches(line, ["重启", "超时"]) is True
    assert log_line_matches(line, ["重启", "磁盘"]) is False


def test_log_search_keeps_original_and_indexes_hits(window) -> None:
    """搜索不再滤行：原文全保留（看上下文），关键字只建命中索引与高亮。"""
    window._log("[srv-003] 重启后 900s 内主机未恢复（超时）")
    window._log("[srv-003] 版本校验通过")

    window.log_search.setText("超时")

    shown = window.log_view.toPlainText()
    assert "未恢复" in shown
    assert "版本校验通过" in shown, "原文被滤掉了 —— 新语义是保留上下文，只跳转"
    assert window._log_highlighter.tokens() == ("超时",)
    assert "命中 1" in window.log_count_label.text()
    assert len(window._log_hits) == 1
    # 搜完直接停在第一处命中上（而不是滚到底）。
    assert "未恢复" in window.log_view.textCursor().selectedText()


def test_log_search_clear_restores_highlight_and_hits(window) -> None:
    """清空搜索框 → 命中索引清空、高亮取消（原文一直都在，无需补回）。"""
    window._log("[srv-003] 第一行")
    window._log("[srv-003] 第二行")
    window.log_search.setText("第二")
    assert "第一行" in window.log_view.toPlainText()
    assert len(window._log_hits) == 1

    window.log_search.setText("")
    shown = window.log_view.toPlainText()
    assert "第一行" in shown and "第二行" in shown
    assert window._log_hits == []
    assert window._log_highlighter.tokens() == ()


def test_log_appends_new_lines_and_hits_while_searching(window) -> None:
    """搜索生效期间新来的日志：原文照样进视图，匹配行补进命中索引。"""
    window.log_search.setText("超时")
    window._log("[srv-003] 重启超时，转人工介入")
    window._log("[srv-003] 一切正常")

    shown = window.log_view.toPlainText()
    assert "转人工介入" in shown
    assert "一切正常" in shown, "新语义不过滤：原文保留便于看上下文"
    assert len(window._log_hits) == 1


def test_log_hit_jump_cycles_between_hits(window) -> None:
    """「下一处/上一处」在命中行之间循环跳转，计数显示「第 n/N 处」。"""
    window._log("[srv-003] 超时之一")
    window._log("[srv-003] 无关行")
    window._log("[srv-003] 超时之二")
    window.log_search.setText("超时")
    assert len(window._log_hits) == 2
    assert window._log_hit_index == 0

    window._log_hit_jump(1)
    assert window._log_hit_index == 1
    assert "超时之二" in window.log_view.textCursor().selectedText()
    assert "第 2/2 处" in window.log_count_label.text()

    window._log_hit_jump(1)  # 到尾后绕回第一处
    assert window._log_hit_index == 0
    assert "超时之一" in window.log_view.textCursor().selectedText()

    window._log_hit_jump(-1)  # 上一处同样绕回
    assert window._log_hit_index == 1


def test_log_search_without_hits_keeps_original(window) -> None:
    """一处都没命中：原文照常全在，命中数为 0，跳转不报错只提示。"""
    window._log("[srv-003] 无关内容")
    window.log_search.setText("绝不出现的词")

    assert "无关内容" in window.log_view.toPlainText()
    assert window._log_hits == []
    window._log_hit_jump(1)  # 应只提示没有命中，不抛异常


# ================================================================== #
# 6. 命令下发的醒目着色（现场反馈："日志里分不清哪条是刚下发的命令"）
# ================================================================== #
def test_log_line_formats_marks_command_lines() -> None:
    """命令行（`` · $ 命令``）整段判为 command；**过程输出行不着色**（保持取证可读）。"""
    from gui.widgets import LOG_TONE_COMMAND, LOG_TONE_PREFIX, log_line_formats

    line = (
        "[10:00:01] [10.0.0.11] 刷写固件　10.0.0.11　已提交 · $ "
        "ps3cli /c1 download file=/tmp/fw.bin"
    )
    spans = log_line_formats(line)
    assert [tone for _start, _len, tone in spans] == [LOG_TONE_PREFIX, LOG_TONE_COMMAND]
    # 命令行片段必须**覆盖到整条命令的结尾**（截半条等于没标）。
    start, length, _tone = spans[-1]
    assert line[start : start + length].endswith("file=/tmp/fw.bin")

    # 前缀只覆盖 ``[时间戳] [主机] ``，不侵入正文。
    assert line[: spans[0][1]] == "[10:00:01] [10.0.0.11] "

    # 过程输出 / 普通日志：只压暗前缀，正文不着色。
    output = "[10:00:01] [10.0.0.11]   Status = Success"
    assert [tone for _s, _l, tone in log_line_formats(output)] == [LOG_TONE_PREFIX]
    plain = "[10:00:01] 配置加载完成"
    assert [tone for _s, _l, tone in log_line_formats(plain)] == [LOG_TONE_PREFIX]
    assert log_line_formats("") == []


def test_log_line_formats_tells_separator_from_bucket_header() -> None:
    """分隔线（整行横线）与分桶标题（横线夹文字）是两种色调，不能混判。

    回归点：``\\S`` 也能匹配 ``─``，早先的判据会把整行横线当成"横线夹文字"的标题。
    """
    from gui.presentation import _LOG_COMMAND_RULE
    from gui.widgets import LOG_TONE_HEADER, LOG_TONE_RULE, log_line_formats

    rule = f"[10:00:01] [10.0.0.11] {_LOG_COMMAND_RULE}"
    assert [tone for _s, _l, tone in log_line_formats(rule)][-1] == LOG_TONE_RULE
    assert [tone for _s, _l, tone in log_line_formats("──── 10.0.0.11 ────")] == [LOG_TONE_HEADER]


def test_log_line_formats_marks_failure_and_history_command() -> None:
    """失败原因行标红；历史 Job 的 ``  command     : …`` 只给**值**上色。"""
    from gui.widgets import (
        LOG_TONE_COMMAND,
        LOG_TONE_FAILURE,
        LOG_TONE_PREFIX,
        log_line_formats,
    )

    failure = "[10:00:01] [10.0.0.11]   ⚠ 失败原因：命令超时未返回"
    assert [tone for _s, _l, tone in log_line_formats(failure)] == [
        LOG_TONE_PREFIX,
        LOG_TONE_FAILURE,
    ]

    history = "  command     : storcli64 /c0 download file=/tmp/fw.bin"
    spans = log_line_formats(history)
    assert [tone for _s, _l, tone in spans] == [LOG_TONE_COMMAND]
    start, length, _tone = spans[0]
    assert history[start : start + length] == "storcli64 /c0 download file=/tmp/fw.bin"

    # 落盘版式里的输出行不是命令：不着色（否则整篇历史日志都变琥珀色）。
    assert log_line_formats("    3b:00.0 RAID bus controller") == []
    assert log_line_formats("  stdout      :") == []


def test_log_view_paints_command_lines_with_the_command_color(window) -> None:
    """真文档上：命令行用主题的命令色 + 加粗，过程输出保持默认色（对比才看得见）。"""
    from PySide6.QtWidgets import QApplication

    from gui.theme import COLORS
    from gui.widgets import LOG_TONE_COMMAND, LOG_TONE_RULE

    window._log("[10.0.0.11] 刷写固件　10.0.0.11　已提交 · $ ps3cli /c1 download file=/tmp/fw.bin")
    window._log("[10.0.0.11]   Status = Success")
    for _ in range(3):
        QApplication.processEvents()

    document = window.log_view.document()

    def _block_of(needle: str):
        for index in range(document.blockCount()):
            block = document.findBlockByNumber(index)
            if needle in block.text():
                return block
        raise AssertionError(f"日志视图里找不到 {needle!r}")

    # 按**文本**定位而不是块号：`_log` 会在新桶首行前插一条分桶标题。
    command_spans = _block_of(" · $ ps3cli").layout().formats()
    assert command_spans, "命令行一个格式都没上色"
    tone = window._log_highlighter.tone_formats()[LOG_TONE_COMMAND]
    assert tone.foreground().color().name() == COLORS["command"].lower()
    assert any(
        span.format.foreground().color().name() == COLORS["command"].lower()
        and span.format.fontWeight() > 400
        for span in command_spans
    ), "命令行未用命令色加粗"
    # 过程输出行：只有前缀被压暗，正文保持默认（不被琥珀色淹没）。
    assert all(
        span.format.foreground().color().name() != COLORS["command"].lower()
        for span in _block_of("Status = Success").layout().formats()
    )
    assert window._log_highlighter.tone_formats()[LOG_TONE_RULE].foreground().color().name() == (
        COLORS["command_rule"].lower()
    )


def test_search_highlight_still_reads_on_top_of_command_color(window) -> None:
    """搜索命中用**填充背景**，落在琥珀金的命令行上依然清晰（回归：两者同为琥珀色系）。"""
    from PySide6.QtGui import QTextFormat
    from PySide6.QtWidgets import QApplication

    from gui.theme import COLORS

    window._log("[10.0.0.11] 刷写固件　10.0.0.11　已提交 · $ ps3cli /c1 download file=/tmp/fw.bin")
    window.log_search.setText("ps3cli")
    for _ in range(3):
        QApplication.processEvents()

    document = window.log_view.document()
    block = next(
        document.findBlockByNumber(index)
        for index in range(document.blockCount())
        if " · $ " in document.findBlockByNumber(index).text()
    )
    # 只统计"真的刷了背景"的片段（未命中段的背景属性没有，color() 会是 invalid）。
    fills = [
        span.format.background().color().name()
        for span in block.layout().formats()
        if span.format.hasProperty(QTextFormat.Property.BackgroundBrush)
    ]
    assert COLORS["warn"].lower() in fills, f"命令行上的搜索命中没填充背景：{fills}"


def test_execution_command_list_colors_commands_and_marks_failures() -> None:
    """右栏「命令与输出」列表：命令行用命令色加粗，失败命令改用失败红。"""
    from gui.main import _ROLE_COMMAND_DETAIL, MainWindow
    from gui.theme import COLORS

    _ensure_app()
    w = MainWindow()
    w._clear_exec_observability()
    w._host_labels["srv001"] = "10.0.0.11"
    w._on_live_event(
        {
            "stage": "upgrade",
            "stage_label": "刷写固件",
            "host_id": "srv001",
            "device_id": "d-1",
            "task_id": "TASK-001",
            "kind": "RUN",
            "command": "ps3cli /c1 download file=/tmp/fw.bin",
            "return_code": 0,
            "timed_out": False,
            "output": "Status = Success",
        }
    )
    w._on_live_event(
        {
            "stage": "upgrade",
            "stage_label": "刷写固件",
            "host_id": "srv001",
            "device_id": "d-1",
            "task_id": "TASK-001",
            "kind": "RUN",
            "command": "ps3cli /c1 download file=/tmp/bad.bin",
            "return_code": 1,
            "timed_out": False,
            "error": "固件校验失败",
            "output": "Error",
        }
    )

    ok_item = w.execution_command_list.item(0)
    bad_item = w.execution_command_list.item(1)
    assert ok_item.foreground().color().name() == COLORS["command"].lower()
    assert ok_item.font().bold() is True
    assert bad_item.foreground().color().name() == COLORS["danger"].lower()
    # 打印还是原文：着色只改显示，命令文本与列表数据不受影响。
    assert "ps3cli /c1 download file=/tmp/bad.bin" in bad_item.text()
    assert "ps3cli /c1 download file=/tmp/fw.bin" in ok_item.data(_ROLE_COMMAND_DETAIL)


def test_exec_command_selection_shows_the_command_not_the_host_id() -> None:
    """选中一条命令 → 详情面板给**完整命令与输出**（不是主机 ID）。

    回归点：``_ROLE_COMMAND_DETAIL`` 早先与 ``_ROLE_HOST_ID`` 共用 UserRole，
    后写的覆盖先写的 —— 详情面板显示的是 ``srv001``，用户永远看不到命令回显。
    """
    from gui.main import MainWindow

    _ensure_app()
    w = MainWindow()
    w._clear_exec_observability()
    w._host_labels["srv001"] = "10.0.0.11"
    w._on_live_event(
        {
            "stage": "upgrade",
            "stage_label": "刷写固件",
            "host_id": "srv001",
            "device_id": "d-1",
            "task_id": "TASK-001",
            "kind": "RUN",
            "command": "ps3cli /c1 download file=/tmp/fw.bin",
            "return_code": 0,
            "timed_out": False,
            "output": "Status = Success",
        }
    )

    w._on_exec_command_selected(w.execution_command_list.item(0))
    detail = w.log_detail.toPlainText()
    assert "srv001" not in detail, "详情面板显示的是主机 ID —— role 又被覆盖了"
    assert "$ ps3cli /c1 download file=/tmp/fw.bin" in detail
    assert "Status = Success" in detail
