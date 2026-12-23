"""Dashboard「最近 Job」表 —— 取代旧实现的**全量文本倾泻**（2026-10-03）。

旧实现把 ``list_jobs(limit=200)`` 的全部结果用 ``f"{job_id:<44}"`` 手工补空格
拼进一个只读文本框：滚不完、不能点、状态没有颜色、长 ID 还会把列挤错位。
本文件钉住新形态的四条承诺：

1. 页面只展示最近 :data:`gui.presentation._DASHBOARD_RECENT_JOBS` 条，
   更早的**说得出被折叠了多少**；
2. 状态列是中文且按色桶上色（成功绿 / 失败红 / 进行中蓝）；
3. job_id 藏在单元格数据位里，**双击一行跳到「日志」页**回看该 Job；
4. 「查看全部」对话框复用刷新缓存，不另读库。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.failure_scenario

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")


def _ensure_app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


@pytest.fixture
def window():
    """真窗口（与 ``test_gui_field_feedback`` 同法）。"""
    from gui.main import MainWindow

    _ensure_app()
    return MainWindow()


def _job(index: int, status: str = "SUCCESS"):
    """造一条最小 Job 行：``_fill_jobs_table`` 只用到这四个属性。"""
    return SimpleNamespace(
        job_id=f"JOB-20260901T0000{index:02d}-GERRY-PC-001",
        status=SimpleNamespace(value=status),
        created_at=datetime(2026, 9, 1, tzinfo=timezone.utc) + timedelta(hours=index),
        host_ids=[f"srv-{index % 3 + 1:03d}"],
    )


def _prime_dashboard(window, jobs) -> None:
    """给 window 装一个只读假 ctx 并跑一次 ``_refresh_dashboard``。"""
    from firmware_manager.config import Settings

    repo = SimpleNamespace(
        all_devices=lambda: [],
        count_devices=lambda: 0,
        tasks_of_job=lambda job_id: [],
        list_jobs=lambda *, limit: list(jobs),
    )
    window._ctx = SimpleNamespace(
        repo=repo,
        settings=Settings(),
        inventory=lambda path: SimpleNamespace(hosts=[]),
    )
    window._refresh_dashboard()


# ================================================================== #
# 1. 只展示最近 N 条，折叠数量要说得出来
# ================================================================== #
def test_dashboard_table_caps_at_recent_jobs(window) -> None:
    from gui.presentation import _DASHBOARD_RECENT_JOBS

    jobs = [_job(i) for i in range(_DASHBOARD_RECENT_JOBS + 18)]
    _prime_dashboard(window, jobs)

    table = window.dashboard_jobs_table
    assert table.rowCount() == _DASHBOARD_RECENT_JOBS
    assert "另有 18 条更早记录" in window.dashboard_jobs_more.text()
    assert f"共 {len(jobs)} 条" in window.dashboard_jobs_summary.text()


def test_dashboard_text_no_longer_dumps_all_jobs(window) -> None:
    """文本区只留总数与待人工处置口径 —— 不再逐行倾泻 Job（旧形态的回归钉）。"""
    jobs = [_job(i, status="FAILED") for i in range(30)]
    _prime_dashboard(window, jobs)

    text = window.dashboard_text.toPlainText()
    assert "明细见下方「最近 Job」表" in text
    assert all(job.job_id not in text for job in jobs[1:])


def test_jobs_card_marks_fetch_limit_as_lower_bound(window) -> None:
    """取数封顶（200 条）时卡片显示 ``200+``，不谎报"总共就 200 个"。"""
    from gui.presentation import _DASHBOARD_JOBS_FETCH_LIMIT

    jobs = [_job(i) for i in range(_DASHBOARD_JOBS_FETCH_LIMIT)]
    _prime_dashboard(window, jobs)

    assert window.stat_labels["jobs"].text() == f"{_DASHBOARD_JOBS_FETCH_LIMIT}+"
    assert f"统计仅取最近 {_DASHBOARD_JOBS_FETCH_LIMIT} 条" in (window.dashboard_jobs_more.text())


def test_dashboard_failure_path_clears_stale_table(window) -> None:
    """读库失败要**清空**旧表 —— 文本说"读取失败"、表里却挂着旧数据最误导人。"""
    _prime_dashboard(window, [_job(i) for i in range(3)])
    assert window.dashboard_jobs_table.rowCount() == 3

    def _boom(*, limit: int) -> list:
        raise RuntimeError("db locked")

    window._ctx.repo.list_jobs = _boom
    window._refresh_dashboard()

    assert window.dashboard_jobs_table.rowCount() == 0
    assert "统计读取失败" in window.dashboard_text.toPlainText()


# ================================================================== #
# 1b. 启动即读库：_ctx 还没建也要列出历史 Job（否则打开软件是一片空白）
# ================================================================== #
def _seed_history_job(settings_path: Path, workspace: Path) -> str:
    """在独立工作区里落一条历史 Job（返回 job_id）。"""
    from datetime import datetime, timezone

    from firmware_manager.cli.context import build_context
    from firmware_manager.constants import JobStatus
    from firmware_manager.core.models.job import UpgradeJob

    job_id = "JOB-20261026T000000-GERRY-PC-001"
    seeder = build_context(settings_path, workspace=workspace)
    try:
        seeder.repo.save_job(
            UpgradeJob(
                job_id=job_id,
                name="dashboard-startup",
                created_by="tester@GERRY-PC",
                controller_host="GERRY-PC",
                created_at=datetime.now(timezone.utc),
                host_ids=("srv001",),
                status=JobStatus.SUCCESS,
            )
        )
    finally:
        seeder.close()
    return job_id


def test_dashboard_loads_history_without_prior_ctx(window, tmp_path: Path) -> None:
    """启动时 ``_ctx is None``：Dashboard 也必须自己把库里的历史 Job 读出来。"""
    settings = tmp_path / "settings.yaml"
    settings.write_text("execution:\n  max_hosts: 2\n", encoding="utf-8")
    job_id = _seed_history_job(settings, tmp_path / "workspace")

    window.settings_edit.setText(str(settings))
    window._ctx = None
    window._ctx_key = None
    window._refresh_dashboard()

    try:
        table = window.dashboard_jobs_table
        assert table.rowCount() == 1
        assert table.item(0, 0).text() == job_id
        assert "共 1 条" in window.dashboard_jobs_summary.text()
        assert window.stat_labels["jobs"].text() == "1"
    finally:
        window._drop_ctx()


def test_dashboard_without_history_shows_empty(window, tmp_path: Path) -> None:
    """库里没有历史 Job：表格为空、汇总行说“暂无 Job”，不是报错也不是残留旧行。"""
    settings = tmp_path / "settings.yaml"
    settings.write_text("execution:\n  max_hosts: 2\n", encoding="utf-8")

    window.settings_edit.setText(str(settings))
    window._ctx = None
    window._ctx_key = None
    window._refresh_dashboard()

    try:
        assert window.dashboard_jobs_table.rowCount() == 0
        assert window.dashboard_jobs_summary.text() == "（暂无 Job）"
        assert window.stat_labels["jobs"].text() == "0"
        assert "（暂无 Job）" in window.dashboard_text.toPlainText()
    finally:
        window._drop_ctx()


# ================================================================== #
# 2. 状态列：中文 + 按色桶上色
# ================================================================== #
def test_dashboard_status_cell_translated_and_colored(window) -> None:
    from PySide6.QtGui import QColor

    from gui.theme import COLORS

    _prime_dashboard(
        window,
        [_job(0, "SUCCESS"), _job(1, "FAILED"), _job(2, "RUNNING")],
    )

    table = window.dashboard_jobs_table
    states = [(row, table.item(row, 1).text()) for row in range(3)]
    assert states == [(0, "成功"), (1, "失败"), (2, "执行中")]
    for row, tone in ((0, "success"), (1, "danger"), (2, "primary")):
        assert table.item(row, 1).foreground().color() == QColor(COLORS[tone])


def test_dashboard_row_carries_job_id_for_jump(window) -> None:
    """job_id 存 UserRole：展示列截不截断都不影响"双击跳哪去"。"""
    job = _job(7, "PARTIAL_SUCCESS")
    _prime_dashboard(window, [job])

    item = window.dashboard_jobs_table.item(0, 0)
    from PySide6.QtCore import Qt

    assert item.data(Qt.ItemDataRole.UserRole) == job.job_id
    assert item.text() == job.job_id


# ================================================================== #
# 3. 双击 → 跳「日志」页并切到该 Job
# ================================================================== #
class _FakeLayout:
    """只给 ``_refresh_log_jobs`` / ``_load_history_job`` 用到的三个成员。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    def job_dir(self, job_id: str) -> Path:
        return self.root / "logs" / job_id

    def job_log(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "job.log"


def _ctx_with_logs(window, tmp_path: Path, job_ids: list[str]) -> None:
    for job_id in job_ids:
        (tmp_path / "logs" / job_id).mkdir(parents=True)
    window._ctx = SimpleNamespace(
        layout=_FakeLayout(tmp_path),
        repo=SimpleNamespace(tasks_of_job=lambda job_id: []),
    )


def test_view_job_log_switches_combo_and_tab(window, tmp_path: Path) -> None:
    from gui.presentation import _TAB_LOG

    _ctx_with_logs(window, tmp_path, ["JOB-A", "JOB-B"])
    window._refresh_log_jobs()

    window._view_job_log("JOB-B")

    assert window.log_source_combo.currentData() == "JOB-B"
    assert window.tabs.tabText(window.tabs.currentIndex()) == _TAB_LOG


def test_view_job_log_without_log_dir_warns_and_stays(window, tmp_path: Path) -> None:
    """库里有的 Job 未必还有日志目录（被清理策略删过）—— 要明说，不静默停着。"""
    _ctx_with_logs(window, tmp_path, ["JOB-A"])
    warned: list[str] = []
    window._warn = warned.append  # type: ignore[method-assign]

    window._view_job_log("JOB-GONE")

    assert warned and "JOB-GONE" in warned[0]
    assert window.log_source_combo.currentData() in ("", None)


def test_dashboard_double_click_jumps_to_log(window, tmp_path: Path) -> None:
    """端到端：刷新出表 → 双击第一行 → 落在日志页且选中的是该 Job。"""
    job = _job(1)
    repo = SimpleNamespace(
        all_devices=lambda: [],
        count_devices=lambda: 0,
        tasks_of_job=lambda job_id: [],
        list_jobs=lambda *, limit: [job],
    )
    from firmware_manager.config import Settings

    window._ctx = SimpleNamespace(
        repo=repo,
        settings=Settings(),
        inventory=lambda path: SimpleNamespace(hosts=[]),
        layout=_FakeLayout(tmp_path),
    )
    (tmp_path / "logs" / job.job_id).mkdir(parents=True)
    window._refresh_dashboard()

    window._on_dashboard_job_activated(0, 0)

    assert window.log_source_combo.currentData() == job.job_id


def test_history_job_lines_render_with_carried_stamp_prefix(window, tmp_path: Path) -> None:
    """历史 Job 载入后**每行都带时间**：事件头行的 ISO 戳换算为本地短戳前缀，
    续行（命令输出）继承所属头行的时间；窗口内第一个头行之前的行无时间可
    继承，不得渲染出空 "[] " 前缀（2026-10-03 现场截图，由 Dashboard 双击
    跳转入口暴露）。"""
    from datetime import datetime

    stamp = (
        datetime.fromisoformat("2026-10-03T06:15:31+00:00").astimezone().strftime("%m-%d %H:%M:%S")
    )
    carry = (
        datetime.fromisoformat("2026-10-03T06:15:00+00:00").astimezone().strftime("%m-%d %H:%M:%S")
    )

    job_id = "JOB-HIST-001"
    job_dir = tmp_path / "logs" / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "job.log").write_text(
        "[2026-10-03T06:15:31+00:00] STATE TASK-001 result: SUCCESS\n"
        '  extra       : {"message": "升级验证通过"}\n',
        encoding="utf-8",
    )
    host_dir = job_dir / "srv-003"
    host_dir.mkdir()
    (host_dir / "host.log").write_text(
        "  Max Arrays = 240\n"  # 头行之前：无时间可继承
        "[2026-10-03T06:15:00+00:00] UPGRADE TASK-001\n"
        "  command     : storcli64 /c1 show\n",
        encoding="utf-8",
    )

    window._ctx = SimpleNamespace(
        layout=_FakeLayout(tmp_path),
        repo=SimpleNamespace(tasks_of_job=lambda jid: []),
    )
    window._load_history_job(job_id)
    window._render_log_view()

    text = window.log_view.toPlainText()
    assert not any(line.startswith("[] ") for line in text.splitlines()), (
        "无时间可继承的行不得渲染出空时间戳前缀"
    )
    # 头行：原 ISO 戳被剥掉，换成本地短戳（不重复显示）
    assert f"[{stamp}] STATE TASK-001 result: SUCCESS" in text
    assert "2026-10-03T06:15" not in text
    # 续行：继承所属事件头行的时间（全局桶与主机桶都是）
    assert f'[{stamp}]   extra       : {{"message": "升级验证通过"}}' in text
    assert f"[{carry}] [host.log] UPGRADE TASK-001" in text
    assert f"[{carry}] [host.log]   command     : storcli64 /c1 show" in text
    # 第一个头行之前的行：只有 [host.log] 标记，不带时间前缀
    assert "[host.log]   Max Arrays = 240" in text


# ================================================================== #
# 3b. 撤掉「向导输出」面板后的日志契约（2026-10-26）
#     结果类输出只有「日志」页一个出口，所以它必须**保证看得见**；
#     同时又不能为了看得见，把用户正在看的实时日志弄丢。
# ================================================================== #
def test_wizard_log_pulls_view_back_to_live(window, tmp_path: Path) -> None:
    """在历史 Job 视图下产出结果：自动切回实时，结果出现在日志页。

    向导页自 2026-10-26 起没有输出框，``_wizard_log`` 是结果类输出的唯一出口。
    若它只写实时存储而不动视图，用户停在历史 Job 上点「预检」将**什么都看不到**。
    """
    _ctx_with_logs(window, tmp_path, ["JOB-A"])
    window._refresh_log_jobs()
    window._view_job_log("JOB-A")
    assert window._log_history_job == "JOB-A"

    window._wizard_log("[预检] 全部通过（8 项）")

    assert window._log_history_job is None
    assert window.log_source_combo.currentData() == ""
    assert "[预检] 全部通过（8 项）" in window.log_view.toPlainText()
    # 向导页没有输出框后，"点了按钮有没有反应"必须在当前页就有回执。
    assert "详情见「日志」页" in window.statusBar().currentMessage()


def test_wizard_log_resets_filters_that_hide_whole_result(window) -> None:
    """主机 / 内容过滤器把整段结果都滤掉时复位到「全部」。

    结果句通常归「(全局)」且不是命令行；用户若正筛着某台主机、或开着
    「只看命令与输出」，不主动复位就等于把结论藏起来了。
    """
    window._host_labels["srv-001"] = "10.0.0.1"
    window._log("srv-001：连接成功")

    host_index = window.log_host_combo.findData("srv-001")
    assert host_index > 0, "主机过滤器里应已出现 srv-001"
    window.log_host_combo.setCurrentIndex(host_index)
    kind_index = window.log_kind_combo.findData("command")
    assert kind_index > 0
    window.log_kind_combo.setCurrentIndex(kind_index)
    assert window.log_view.toPlainText().strip() == ""  # 两侧过滤把唯一一行都滤掉了

    window._wizard_log("[预检] 全部通过（8 项）")

    assert window.log_host_combo.currentIndex() == 0
    assert window.log_kind_combo.currentIndex() == 0
    assert "[预检] 全部通过（8 项）" in window.log_view.toPlainText()


def test_viewing_history_does_not_clobber_live_log(window, tmp_path: Path) -> None:
    """看历史 Job 期间产生的实时行留在实时账上，切回来能看见。

    旧实现 ``_load_history_job`` 直接覆盖 ``_log_buckets``、切回实时又不恢复，
    导致"看一眼历史"就把本次运行的结果整份丢掉。
    """
    window._log("本次运行：开始扫描")
    _ctx_with_logs(window, tmp_path, ["JOB-A"])
    window._refresh_log_jobs()
    window._view_job_log("JOB-A")

    window._log("历史查看期间产生的实时行")
    assert "历史查看期间产生的实时行" not in window.log_view.toPlainText()

    window.log_source_combo.setCurrentIndex(window.log_source_combo.findData(""))

    text = window.log_view.toPlainText()
    assert "本次运行：开始扫描" in text
    assert "历史查看期间产生的实时行" in text


# ================================================================== #
# 4. 展示层纯函数（可脱离 Qt 单测）
# ================================================================== #
def test_job_status_label_covers_all_job_status_values() -> None:
    """词表必须盖全 ``JobStatus``：漏一个键，表格里就是一串英文常量。"""
    from firmware_manager.constants import JobStatus
    from gui.presentation import _job_status_label

    for status in JobStatus:
        label = _job_status_label(status.value)
        assert label != status.value, f"{status.value} 没有中文展示名"
        assert label
    assert _job_status_label("WHAT_IS_THIS") == "WHAT_IS_THIS"
    assert _job_status_label("") == "—"


def test_job_status_tone_buckets() -> None:
    from gui.presentation import _job_status_tone

    assert _job_status_tone("SUCCESS") == "success"
    assert _job_status_tone("PARTIAL_SUCCESS") == "warn"
    assert _job_status_tone("FAILED") == "danger"
    assert _job_status_tone("ROLLBACK_FAILED") == "danger"
    assert _job_status_tone("RUNNING") == "primary"
    assert _job_status_tone("CANCELLED") == "muted"
    assert _job_status_tone(None) == "muted"


def test_history_line_stamp_pure_function() -> None:
    """``_history_line_stamp``：头行识别 + 本地短戳换算；其余原样返回。"""
    from datetime import datetime

    from gui.presentation import _history_line_stamp

    expected = (
        datetime.fromisoformat("2026-10-03T06:15:31.614181+00:00")
        .astimezone()
        .strftime("%m-%d %H:%M:%S")
    )
    stamp, body = _history_line_stamp("[2026-10-03T06:15:31.614181+00:00] UPGRADE TASK-001 d-0000")
    assert stamp == expected
    assert body == "UPGRADE TASK-001 d-0000"

    # 续行 / 非头行：无戳，原文返回
    assert _history_line_stamp("  command     : storcli64 /c1 show") == (
        "",
        "  command     : storcli64 /c1 show",
    )
    assert _history_line_stamp("[host.log] Max Arrays = 240") == (
        "",
        "[host.log] Max Arrays = 240",
    )
    # 形状对但不可能是真日期：解析失败降级为无戳，不抛异常
    assert _history_line_stamp("[2026-99-99T99:99:99+00:00] BROKEN") == (
        "",
        "[2026-99-99T99:99:99+00:00] BROKEN",
    )
