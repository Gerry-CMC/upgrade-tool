"""§28 『任务执行』页签 —— 步骤条 / 环形图 / 状态本地化 / 视图刷新。

V1.5 新增的可视化面板（参照 PRD §22 示意图），覆盖以下硬约束：

* :class:`WorkflowStepper` 接受步骤名并能标 done/current/pending；
* :class:`CircularProgressChart` 能按比例画三段；
* 状态名是**单边翻译**（EN → CN），无英文 ↔ 中文双向漂移；
* ``_refresh_execution_view`` 把快照喂进表格 / 环形图 / 事件流。

纯函数 / 纯渲染部分（步骤条 + 环形图）可直接构造测试；
GUI 集成部分（``_refresh_execution_view``）构造窗口后注入 mock payload。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.failure_scenario

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")


def _ensure_app():
    """每个测试构造 QWidget 之前调一次 —— 没有 QApplication 的话 QWidget 会当场崩。"""
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------------- #
# 状态名翻译（最容易被破坏的「单边映射」）
# ---------------------------------------------------------------------- #
def test_state_label_is_a_one_way_translation() -> None:
    """Core 写出来的状态名是英文常量；展示必须是中文。

    反向（CN → EN）**永远不应发生**，故这里只断言：每条值都是中文（不是 ASCII 串），
    且键集合固定（Core 状态机新增/删除时这里必须同步）。
    """
    from gui.main import _STATE_LABEL

    expected_keys = {
        "PENDING",
        "DISCOVERING",
        "DISCOVERY_DONE",
        "PRECHECK",
        "PRECHECK_DONE",
        "BACKUP",
        "BACKUP_DONE",
        "FLASHING",
        "VERIFYING",
        "VERIFY_DONE",
        "DONE",
        "SKIPPED",
        "FAILED",
        "ABORTED",
        "BLOCKED",
        "DEVICE_LOST",
        "HOST_UNREACHABLE",
    }
    assert set(_STATE_LABEL.keys()) == expected_keys
    for key, value in _STATE_LABEL.items():
        # 中文译名里至少应有一个汉字字符（防止哪天把 DONE 又写成 "DONE"）。
        assert any("\u4e00" <= ch <= "\u9fff" for ch in value), (key, value)
        # 不要把 key 直接当 value（防止哪天只填了大写英文）。
        assert value.upper() != key.upper(), (key, value)


def test_terminal_state_classification() -> None:
    """成功 / 失败的判定独立于翻译表，避免哪天改了 _STATE_LABEL 把成功判错。"""
    from gui.main import MainWindow

    # 走类方法（staticmethod）不需实例
    assert MainWindow._is_terminal_success("DONE") is True
    assert MainWindow._is_terminal_success("成功") is False  # 中文不行
    assert MainWindow._is_terminal_failure("FAILED") is True
    assert MainWindow._is_terminal_failure("ABORTED") is True
    assert MainWindow._is_terminal_failure("ROLLBACK_FAILED") is True
    assert MainWindow._is_terminal_failure("FLASHING") is False
    assert MainWindow._is_terminal_failure("DONE") is False


# ---------------------------------------------------------------------- #
# WorkflowStepper —— 纯渲染组件
# ---------------------------------------------------------------------- #
def test_workflow_stepper_tracks_current_index() -> None:
    """set_steps + set_current 后，current_index 应正确反映。"""
    from gui.widgets import WorkflowStepper

    _ensure_app()
    s = WorkflowStepper(["扫描设备", "匹配版本", "制定计划", "执行升级", "生成报告"])
    assert s.current_index() == -1
    s.set_current(2)
    assert s.current_index() == 2
    s.set_step_state(0, "done")
    assert s.current_index() == 2  # 仍以 current 为准
    s.set_step_state(2, "done")
    s.set_step_state(3, "current")
    assert s.current_index() == 3


def test_workflow_stepper_marks_previous_steps_done() -> None:
    """set_current(3) 应让 [0..3) 都标 done、3 标 current、其余 pending。"""
    from gui.widgets import WorkflowStepper

    _ensure_app()
    s = WorkflowStepper(["a", "b", "c", "d", "e"])
    s.set_current(3)
    states = s._states
    assert states[0] == "done"
    assert states[1] == "done"
    assert states[2] == "done"
    assert states[3] == "current"
    assert states[4] == "pending"


def test_workflow_stepper_handles_empty_steps() -> None:
    """空步骤列表不能崩（paintEvent 要早返）。"""
    from gui.widgets import WorkflowStepper

    _ensure_app()
    s = WorkflowStepper()
    s.set_steps([])
    # 触发 paintEvent 不抛异常
    s.update()


# ---------------------------------------------------------------------- #
# CircularProgressChart —— 纯渲染组件
# ---------------------------------------------------------------------- #
def test_circular_chart_total_is_sum_of_segments() -> None:
    """set_data 后 total 字段应是三段之和。"""
    from gui.widgets import CircularProgressChart

    _ensure_app()
    c = CircularProgressChart()
    c.set_data(success=18, in_progress=4, failed=1)
    assert c._total_label == "23"
    assert c._success == 18
    assert c._in_progress == 4
    assert c._failed == 1


def test_circular_chart_total_label_can_be_overridden() -> None:
    """set_total_label 覆盖默认总数（用于显示百分比等）。"""
    from gui.widgets import CircularProgressChart

    _ensure_app()
    c = CircularProgressChart()
    c.set_data(success=1, in_progress=0, failed=0)
    assert c._total_label == "1"
    c.set_total_label("100%")
    assert c._total_label == "100%"


def test_circular_chart_handles_zero_segments() -> None:
    """三段都为零时不能崩（paintEvent 走空态分支）。"""
    from gui.widgets import CircularProgressChart

    _ensure_app()
    c = CircularProgressChart()
    c.set_data(success=0, in_progress=0, failed=0)
    c.update()  # 不抛异常


def test_circular_chart_clamps_negative_inputs() -> None:
    """负数按 0 处理 —— 防止上游 bug 让弧线"反着画"。"""
    from gui.widgets import CircularProgressChart

    _ensure_app()
    c = CircularProgressChart()
    c.set_data(success=-5, in_progress=-1, failed=-2)
    assert c._success == 0
    assert c._in_progress == 0
    assert c._failed == 0
    assert c._total_label == "0"


# ---------------------------------------------------------------------- #
# _refresh_execution_view —— 集成（构造 MainWindow + mock payload）
# 必须跑在子进程里（参见 fwmanager-dev skill §3）：无头 Linux 上
# QFontDatabase 可能让解释器 abort。
# ---------------------------------------------------------------------- #
def test_execution_view_refresh_renders_chart_and_table() -> None:
    """payload 喂进去 → 服务器表 / 事件流 / 环形图都刷新到对应数据。"""
    from gui.main import MainWindow

    _ensure_app()
    w = MainWindow()
    payload = {
        "schema_version": 1,
        "job_id": "test-job",
        "devices_total": 5,
        "finished": 2,
        "in_progress": 2,
        "devices": [
            {
                "host_id": "h1",
                "device_id": "d-01",
                "state": "DONE",
                "stage_started_at": "2026-09-21T10:00:00Z",
                "attempt": 1,
                "error_code": None,
            },
            {
                "host_id": "h2",
                "device_id": "d-02",
                "state": "DONE",
                "stage_started_at": "2026-09-21T10:01:00Z",
                "attempt": 1,
                "error_code": None,
            },
            {
                "host_id": "h3",
                "device_id": "d-03",
                "state": "FLASHING",
                "stage_started_at": "2026-09-21T10:02:00Z",
                "attempt": 1,
                "error_code": None,
            },
            {
                "host_id": "h4",
                "device_id": "d-04",
                "state": "PRECHECK",
                "stage_started_at": "2026-09-21T10:03:00Z",
                "attempt": 0,
                "error_code": None,
            },
            {
                "host_id": "h5",
                "device_id": "d-05",
                "state": "FAILED",
                "stage_started_at": "2026-09-21T10:04:00Z",
                "attempt": 2,
                "error_code": "FLASH_TIMEOUT",
            },
        ],
        "manual_actions": [],
    }
    w._refresh_execution_view(payload)
    # 服务器表行数 = 设备数
    assert w.execution_server_table.rowCount() == 5
    # 环形图三段计数
    assert w.execution_chart._success == 2
    assert w.execution_chart._in_progress == 2  # FLASHING + PRECHECK
    assert w.execution_chart._failed == 1
    # 事件流：每台设备一条
    assert w.execution_event_list.count() == 5


def test_execution_view_empty_payload_shows_placeholder() -> None:
    """空 payload → 显示空态提示（不画表格）。

    用 :py:meth:`QWidget.isHidden` 而不是 :py:meth:`isVisible`：后者在窗口未
    ``show()`` 时对任何子控件都返回 ``False``，断言永远为空（Qt 设计上
    ``isVisible`` 表示"在屏幕上实际可见"，与"我刚 setVisible(True)"不同）。
    """
    from gui.main import MainWindow

    _ensure_app()
    w = MainWindow()
    # 先给一次正常快照让它进入"有数据"态
    w._refresh_execution_view(
        {
            "devices": [
                {
                    "host_id": "h1",
                    "device_id": "d",
                    "stage_started_at": "2026-09-21T10:00:00Z",
                    "state": "DONE",
                    "attempt": 1,
                    "error_code": None,
                }
            ],
        }
    )
    assert w.execution_empty_label.isHidden() is True
    # 再清空 → 空态提示重新可见
    w._refresh_execution_view({})
    assert w.execution_empty_label.isHidden() is False
    # 表格应清空
    assert w.execution_server_table.rowCount() == 0


def test_execution_view_localizes_state_names() -> None:
    """服务器表第 6 列（状态）展示的是中文标签，不是 FSM 英文枚举。"""
    from gui.main import MainWindow

    _ensure_app()
    w = MainWindow()
    payload = {
        "devices_total": 1,
        "devices": [
            {
                "host_id": "h1",
                "device_id": "d-01",
                "state": "FLASHING",
                "stage_started_at": "2026-09-21T10:00:00Z",
                "attempt": 1,
                "error_code": None,
            },
        ],
    }
    w._refresh_execution_view(payload)
    item = w.execution_server_table.item(0, 5)
    assert item is not None
    assert item.text() == "刷写中"
