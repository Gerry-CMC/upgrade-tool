"""日志页「打开 Job / 报告 / 日志目录」—— 没有 Job 也要能直接打开。

2026-10-26 现场反馈：刚打开软件、还没跑过任何一个 Job 时，这三个按钮只会弹
一句“还没有 Job”。可用户要的往往是“先看看产物落在哪”。现在没有具体 Job 时
分别退到：

* 「打开 Job 目录」→ 工作区根（logs / reports / backup 与数据库都在这里）
* 「打开报告目录」→ ``reports/``（全部历史报告）
* 「打开日志目录」→ ``logs/``（全部历史 Job 的日志目录）

有 Job 时行为不变：仍打开该 Job 自己的 ``logs/<JOB_ID>/`` 与 ``reports/<JOB_ID>/``。
"""

from __future__ import annotations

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
    """真窗口；``_open_dir`` 由各用例替换成记录器（不真的拉起文件管理器）。"""
    from gui.main import MainWindow

    _ensure_app()
    return MainWindow()


class _FakeLayout:
    """只实现三个“打开目录”方法用到的路径计算。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    def job_dir(self, job_id: str) -> Path:
        return self.root / "logs" / job_id

    def reports_dir(self, job_id: str) -> Path:
        return self.root / "reports" / job_id


def _capture_open(window) -> list[Path]:
    opened: list[Path] = []
    window._open_dir = lambda path: opened.append(Path(path))  # type: ignore[method-assign]
    return opened


def test_without_job_opens_workspace_roots(window, tmp_path: Path) -> None:
    """没有 Job：三个按钮分别打开 工作区根 / reports / logs，且不弹“还没有 Job”。"""
    warned: list[str] = []
    window._warn = warned.append  # type: ignore[method-assign]
    window._ctx = SimpleNamespace(layout=_FakeLayout(tmp_path))
    window._current_job_id = None
    opened = _capture_open(window)

    window._open_job_dir()
    window._open_report_dir()
    window._open_log_dir()

    assert opened == [tmp_path, tmp_path / "reports", tmp_path / "logs"]
    # 集合目录不存在时先建出来再打开（否则文件管理器落空，像按钮没反应）。
    assert (tmp_path / "reports").is_dir()
    assert (tmp_path / "logs").is_dir()
    assert warned == []


def test_with_job_opens_job_scoped_dirs(window, tmp_path: Path) -> None:
    """有 Job 时仍打开该 Job 自己的目录（既有行为不变）。"""
    window._ctx = SimpleNamespace(layout=_FakeLayout(tmp_path))
    window._current_job_id = "JOB-20261026T000000-GERRY-PC-001"
    opened = _capture_open(window)

    window._open_job_dir()
    window._open_report_dir()
    window._open_log_dir()

    job_id = window._current_job_id
    assert opened == [
        tmp_path / "logs" / job_id,
        tmp_path / "reports" / job_id,
        tmp_path / "logs" / job_id,
    ]


def test_without_ctx_builds_it_from_settings(window, tmp_path: Path) -> None:
    """启动后还没建上下文：点按钮自己装配，落点是配置同级的 workspace。"""
    settings = tmp_path / "settings.yaml"
    settings.write_text("execution:\n  max_hosts: 2\n", encoding="utf-8")
    window.settings_edit.setText(str(settings))
    window._ctx = None
    window._ctx_key = None
    window._current_job_id = None
    opened = _capture_open(window)

    try:
        window._open_job_dir()
        window._open_report_dir()
        window._open_log_dir()
    finally:
        window._drop_ctx()

    workspace = tmp_path / "workspace"
    assert opened == [workspace, workspace / "reports", workspace / "logs"]
