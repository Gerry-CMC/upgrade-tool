"""Worker 的失败上报（P0-3 / P0-4 / P0-5 回归）。

三条各自对应一次"失败被显示成成功"：

* **P0-4**：``ScanWorker`` 逐主机入库用的是 ``_guard``，异常被吞成 ``None`` 之后仍然
  无条件 ``finished_ok(ok=True)`` → 界面说"扫描完成"，而「② 生成计划」一台设备都拿不到，
  用户把归因完全搞反。修法：入库走 ``_guard_silent``，成败累积进 ``persisted``，
  末尾只发**一次**终态信号。
* **P0-5**：``_guard`` 失败时会发 ``failed`` + ``finished_ok(ok=False)`` 两个信号，
  而 ``_on_distribute_done`` 不看 ``ok`` 就把状态改写成"传送完成" → 最终界面显示成功。
* **P0-3**：``_on_thread_finished`` 只丢 ``self._thread`` 引用，既不 ``deleteLater``
  也不复位 ``self._worker``。
"""

from __future__ import annotations

import pytest

import firmware_manager.transport.reachability as reachability


def _all_unreachable(hosts, **_kwargs):
    """把每台主机都判成 TCP 不可达 —— 用例因此**不建 SSH 连接**（离线、快速）。"""
    return {host.id: "connection refused" for host in hosts}


# ---------------------------------------------------------------------- #
# P0-4 —— ScanWorker 的入库失败
# ---------------------------------------------------------------------- #
def test_scan_worker_reports_db_write_failure_as_not_ok(ctx, host, monkeypatch) -> None:
    """写库失败：``failed`` 要留痕，``finished_ok`` 只能有一次且 ``ok=False``。"""
    from gui.workers import ScanWorker

    monkeypatch.setattr(reachability, "probe_hosts", _all_unreachable)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(ctx.repo, "upsert_host", _boom)

    worker = ScanWorker(ctx=ctx, hosts=[host])
    payloads: list[dict] = []
    failures: list[str] = []
    worker.finished_ok.connect(payloads.append)
    worker.failed.connect(failures.append)

    worker.run()

    assert failures, "入库失败必须留下 failed（含 traceback），否则现场无从取证"
    assert len(payloads) == 1, "终态信号只能发一次：旧实现发了两次，两个 ok 互相打架"
    assert payloads[0]["ok"] is False, "写库失败不能被报成扫描成功（P0-4）"


def test_scan_worker_healthy_db_still_reports_ok(ctx, host, monkeypatch) -> None:
    """反向对照：入库成功时 ``ok`` 必须仍是 ``True``（修 P0-4 不许把成功也打成失败）。"""
    from gui.workers import ScanWorker

    monkeypatch.setattr(reachability, "probe_hosts", _all_unreachable)

    worker = ScanWorker(ctx=ctx, hosts=[host])
    payloads: list[dict] = []
    worker.finished_ok.connect(payloads.append)

    worker.run()

    assert len(payloads) == 1
    assert payloads[0]["ok"] is True
    assert payloads[0]["failures"], "这台主机报的是「没认出设备」，不是「扫描失败」"


# ---------------------------------------------------------------------- #
# P0-5 / P0-3 —— MainWindow 侧
# ---------------------------------------------------------------------- #
@pytest.fixture()
def window():
    """一个真实 MainWindow（不连真主机、不起后台线程）。"""
    pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    win = MainWindow()
    # ``_warn`` 会弹**模态框**，无头/CI 上会直接挂住用例。
    win._warns: list[str] = []
    win._warn = lambda message: win._warns.append(str(message))  # type: ignore[method-assign]
    yield win
    thread = win._thread
    if thread is not None and thread.isRunning():
        thread.quit()
        thread.wait(3000)


def test_distribute_failure_is_not_overwritten_by_success(window) -> None:
    """``ok=False`` 的终态**不得**把状态栏改写成"传送完成"（P0-5）。"""
    window.statusBar().showMessage("失败")
    payload = {"ok": False, "error": "boom", "verdict": "1/1 台主机失败"}

    window._on_distribute_done(payload)

    assert "传送完成" not in window.statusBar().currentMessage(), "失败被成功文案覆盖了"
    assert window._last_distribute == payload, "结果仍要留档（接力/详情面板要用）"


def test_distribute_success_sets_done_status(window) -> None:
    """反向对照：成功路径仍要说"传送完成"。"""
    window._clear_log()
    window._on_distribute_done({"ok": True, "verdict": "2/2 台主机", "files": 0})

    assert "传送完成" in window.statusBar().currentMessage()


def test_thread_finished_releases_thread_and_worker(window) -> None:
    """线程退出后必须回收 QThread 并复位 Worker 引用（P0-3）。"""
    from PySide6.QtCore import QThread

    thread = QThread(window)
    window._thread = thread
    window._worker = object()

    window._on_thread_finished()

    assert window._thread is None
    assert window._worker is None, "_on_cancel 的 if self._worker is None 守卫依赖它被复位"
