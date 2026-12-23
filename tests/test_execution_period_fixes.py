"""B3-13：执行期（长任务）的正确性 / 内存缺陷回归。

覆盖 8 个缺陷里的 6 类：

* **P1 顶层异常兜底** —— ``_run_worker`` 曾把 ``thread.started`` 直接接到 ``worker.run``，
  ``run()`` 里未被 ``_guard`` 包住的语句（构造 JobOrchestrator / _task_row）一抛异常，
  终态信号与 ``thread.quit()`` 都不会发生，``self._thread`` 永远 ``isRunning``；
* **逐步推进不再整表重建** —— 每步 setRowCount(0) 逐行重填 + 两条 label 查询；
* **快照轮询停 / 重启** —— 停止不置空会复用旧 Job 的 worker，重新勾选会回灌旧快照；
* **轮询间隔生效** —— set_interval 要改到正在跑的 QTimer，不能只改属性；
* **日志内存有界** —— 日志视图 block 数与分桶行数都要封顶；
* **建议命令的 Job 归属** —— 行要自带 job_id，不能等收口才赋值 _current_job_id。

每个用例的 docstring 注明"删掉对应修复即变红"的负向口径。
"""

from __future__ import annotations

import os
import time
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

from PySide6.QtWidgets import QApplication


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def window():
    from gui.main import MainWindow

    _app()
    win = MainWindow()
    win._warns = []
    win._warn = lambda message: win._warns.append(str(message))  # type: ignore[method-assign]
    # 单测不起后台线程，也不需要 import 预热。
    win._preload_worker_imports = lambda: None  # type: ignore[method-assign]
    yield win
    for name in ("_close_poll_timer", "_exec_refresh_timer"):
        timer = getattr(win, name, None)
        if timer is not None:
            timer.stop()
    worker = win._snapshot_worker
    if worker is not None:
        worker.stop()
    thread = win._thread
    if thread is not None and thread.isRunning():
        thread.quit()
        thread.wait(3000)


def _row(host="h1", device="d-1", job="JOB-1", state="PENDING") -> dict:
    return {
        "task_id": f"TASK-{device}",
        "job_id": job,
        "host_id": host,
        "device_id": device,
        "state": state,
        "final_state": state,
        "error_code": "",
        "error_message": "",
    }


# ---------------------------------------------------------------------- #
# P1：run() 顶层异常也必须收尾线程
# ---------------------------------------------------------------------- #
def test_run_guarded_turns_unguarded_exception_into_failure() -> None:
    """run() 里未被 _guard 包住的异常 → failed + 一次 ok=False 终态。"""
    from gui.workers import _BaseWorker

    class _Worker(_BaseWorker):
        def run(self) -> None:
            raise RuntimeError("boom in run")

    worker = _Worker()
    failures: list[str] = []
    payloads: list[dict] = []
    worker.failed.connect(failures.append)
    worker.finished_ok.connect(payloads.append)

    worker.run_guarded()

    assert failures and "boom in run" in failures[0], "顶层异常没有上报 failed"
    assert len(payloads) == 1 and payloads[0]["ok"] is False, "顶层异常没有发终态"


def test_run_guarded_never_double_sends_terminal() -> None:
    """run() 自己发过终态又抛异常时，终态信号仍只发一次（幂等）。"""
    from gui.workers import _BaseWorker

    class _Worker(_BaseWorker):
        def run(self) -> None:
            self._send_terminal({"ok": True})
            raise RuntimeError("late failure")

    worker = _Worker()
    payloads: list[dict] = []
    worker.finished_ok.connect(payloads.append)

    worker.run_guarded()

    assert len(payloads) == 1, "终态信号重复：界面槽函数会跑两遍，两次结果互相覆盖"


def test_run_worker_quits_thread_even_when_run_raises(window) -> None:
    """_run_worker 必须接到 run_guarded：异常后线程仍要收尾并复位状态。

    负向：把 getattr(worker, "run_guarded", worker.run) 改回 worker.run ——
    thread.quit() 永不调用，本用例在 5 秒超时后断言 window._thread is None 失败。
    """
    from gui.workers import _BaseWorker

    class _Worker(_BaseWorker):
        def run(self) -> None:
            raise RuntimeError("boom in run")

    worker = _Worker()
    failures: list[str] = []
    worker.failed.connect(failures.append)

    window._run_worker(worker)

    deadline = time.monotonic() + 5.0
    while window._thread is not None and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)

    assert failures, "异常必须上报 failed，而不是只打到 stderr"
    assert window._thread is None, (
        "run() 顶层异常后线程没收尾：_thread 永远 isRunning，后续任务全被守卫挡掉"
    )
    assert window._worker is None


# ---------------------------------------------------------------------- #
# 逐步推进：就地增量 + label 缓存（不再每步整表重建 / 打两条查询）
# ---------------------------------------------------------------------- #
def test_incremental_progress_does_not_rebuild_the_whole_table(window) -> None:
    """一次刷写里一台设备推进几十步，只有首次点名允许整表重建。

    负向：删掉 _on_task_progress 里的就地更新 / 把 _schedule_exec_view_refresh
    换回直接 _refresh_execution_view_from_rows()，计数会每步 +1 而红。
    """
    calls = {"fill": 0}
    original = window._fill_table

    def _spy(table, rows):
        if table is window.execution_server_table:
            calls["fill"] += 1
        return original(table, rows)

    window._fill_table = _spy  # type: ignore[method-assign]

    window._on_exec_roster([_row()])
    assert calls["fill"] == 1, "前置条件：首次点名应整表重建一次"

    for state in ("PRECHECK", "BACKUP", "FLASHING", "REBOOT_PENDING"):
        window._on_task_progress(_row(state=state))

    assert calls["fill"] == 1, "逐步推进仍在整表重建（旧实现每步 setRowCount(0)）"
    from gui.main import _exec_state_label

    assert window.execution_server_table.rowCount() == 1
    assert window.execution_server_table.item(0, 5).text() == _exec_state_label("REBOOT_PENDING"), (
        "就地更新没有把状态列画出来：信号一到表里看得见的契约被破坏"
    )


def test_cached_execution_hostnames_only_queries_missing_ids(window) -> None:
    """主机名查询要有会话级缓存：重复 id 不再各打一次库。"""
    window._ctx = object()  # 非 None 即走缓存路径（查询本身被替换）
    calls: list[set] = []

    def _lookup(ids):
        calls.append({str(i) for i in ids})
        return {str(i): (str(i), "10.0.0.1") for i in ids}

    window._execution_lookup_hostnames = _lookup  # type: ignore[method-assign]

    assert window._cached_execution_hostnames({"h1"})["h1"] == ("h1", "10.0.0.1")
    window._cached_execution_hostnames({"h1", "h2"})

    assert calls == [{"h1"}, {"h2"}], "缓存没命中：重复主机还在重复查库"


def test_cached_execution_device_labels_only_queries_missing_ids(window) -> None:
    """产品型号查询同样只补查缺失的 device_id。"""
    window._ctx = object()
    calls: list[set] = []

    def _lookup(ids):
        calls.append({str(i) for i in ids})
        return {str(i): "Linkdata 3260-10i" for i in ids}

    window._execution_lookup_device_labels = _lookup  # type: ignore[method-assign]

    window._cached_execution_device_labels({"d-1"})
    window._cached_execution_device_labels({"d-1", "d-2"})

    assert calls == [{"d-1"}, {"d-2"}], "型号缓存没命中：重复设备还在重复查库"


# ---------------------------------------------------------------------- #
# 快照轮询：停止即断开、重新开启按当前 Job 新建
# ---------------------------------------------------------------------- #
def test_detach_snapshot_worker_stops_and_nulls(window) -> None:
    """_stop_snapshot_polling 必须停表 + 置空，否则旧 Job 快照会回灌。"""
    from gui.workers import JobSnapshotWorker

    worker = JobSnapshotWorker(layout=None, job_id="JOB-OLD", interval_ms=1000)
    worker.start()
    window._snapshot_worker = worker

    window._stop_snapshot_polling()

    assert window._snapshot_worker is None
    assert not worker._timer.isActive(), "停止后定时器还在跑，会把旧 Job 快照灌回来"


def test_start_snapshot_polling_replaces_the_old_worker(window) -> None:
    """起新一轮轮询时必须先断开旧 worker，并按新 job_id 建新的。"""
    from gui.workers import JobSnapshotWorker

    old = JobSnapshotWorker(layout=None, job_id="JOB-OLD", interval_ms=2000)
    old.start()
    window._snapshot_worker = old
    window._ctx = types.SimpleNamespace(layout=None)
    window.auto_refresh.blockSignals(True)
    window.auto_refresh.setChecked(False)
    window.auto_refresh.blockSignals(False)

    window._start_snapshot_polling("JOB-NEW")

    assert window._snapshot_worker is not None
    assert window._snapshot_worker is not old, "重新开启自动刷新复用了旧 Job 的 worker"
    assert window._snapshot_worker._job_id == "JOB-NEW"
    assert not old._timer.isActive()


def test_toggle_auto_refresh_recreates_worker_for_current_job(window) -> None:
    """重新勾选「自动刷新」= 按当前 Job 新建 worker，而不是复用旧实例。"""
    called: list[str] = []
    window._start_snapshot_polling = lambda job_id: called.append(job_id)  # type: ignore[method-assign]
    window._current_job_id = "JOB-NEW"
    window.auto_refresh.blockSignals(True)
    window.auto_refresh.setChecked(True)
    window.auto_refresh.blockSignals(False)

    window._toggle_auto_refresh()

    assert called == ["JOB-NEW"], "重新勾选自动刷新没有按当前 Job 新建 worker"


# ---------------------------------------------------------------------- #
# 轮询间隔：改到正在跑的 QTimer
# ---------------------------------------------------------------------- #
def test_snapshot_set_interval_updates_the_running_timer() -> None:
    """定时器已建时 set_interval 必须改 QTimer，不能只改属性。"""
    from gui.workers import JobSnapshotWorker

    worker = JobSnapshotWorker(layout=None, job_id="JOB-1", interval_ms=2000)
    worker.start()
    try:
        assert worker._timer.interval() == 2000
        worker.set_interval(1234)
        assert worker._interval == 1234
        assert worker._timer.interval() == 1234, (
            "只改属性没改 QTimer：正在跑的轮询仍按旧间隔触发，控件调了等于没调"
        )
    finally:
        worker.stop()


def test_restart_snapshot_timer_pushes_interval_to_worker(window) -> None:
    """「间隔(ms)」控件的改动要透传到 worker。"""
    from gui.workers import JobSnapshotWorker

    seen: list[int] = []
    worker = JobSnapshotWorker(layout=None, job_id="JOB-1", interval_ms=1000)
    worker.set_interval = lambda value: seen.append(value)  # type: ignore[method-assign]
    window._snapshot_worker = worker
    window.refresh_interval.blockSignals(True)
    window.refresh_interval.setValue(1500)
    window.refresh_interval.blockSignals(False)

    window._restart_snapshot_timer()

    assert seen == [1500]


# ---------------------------------------------------------------------- #
# 日志内存有界
# ---------------------------------------------------------------------- #
def test_log_view_has_a_hard_block_cap(window) -> None:
    """日志视图必须有 block 上限（长任务日志只增不减）。"""
    assert window.log_view.maximumBlockCount() > 0, "日志视图没有上限，会把内存吃光"


def test_log_buckets_are_bounded_deques() -> None:
    """分桶是 deque(maxlen=)：只保留最近的行，最旧的自动丢弃。"""
    from gui.refresh import _LOG_BUCKET_MAX_LINES, _new_log_bucket

    bucket = _new_log_bucket()
    for index in range(_LOG_BUCKET_MAX_LINES + 25):
        bucket.append(("", f"line {index}"))

    assert len(bucket) == _LOG_BUCKET_MAX_LINES
    assert bucket[-1][1] == f"line {_LOG_BUCKET_MAX_LINES + 24}"


def test_log_writes_into_bounded_bucket(window, monkeypatch) -> None:
    """_log 写进的分桶同样有界（把上限调小后仍只留最近几行）。"""
    import gui.refresh as refresh
    from gui.main import _LOG_GLOBAL

    monkeypatch.setattr(refresh, "_LOG_BUCKET_MAX_LINES", 5)
    window._log_buckets.clear()
    for index in range(12):
        window._log(f"tick {index}")

    bucket = window._log_buckets[_LOG_GLOBAL]
    assert len(bucket) == 5
    assert bucket[-1][1] == "tick 11"


# ---------------------------------------------------------------------- #
# 建议命令的 Job 归属
# ---------------------------------------------------------------------- #
def test_task_row_carries_job_id() -> None:
    """_task_row 必须随行携带 job_id。"""
    from gui.workers import _task_row

    task = types.SimpleNamespace(
        task_id="TASK-1",
        job_id="JOB-42",
        host_id="h1",
        device_id="d-1",
        pci_address="",
        components=(),
        state=None,
        final_state=None,
        error_code=None,
        error_message="",
    )

    assert _task_row(task)["job_id"] == "JOB-42"


def test_suggested_command_uses_the_rows_job_not_the_stale_current_job(window) -> None:
    """一行建议命令要拼本行所属的 Job，而不是执行期还没赋值的 _current_job_id。

    负向：把 _manual_entries_from_exec_rows 的 row.get("job_id") or 去掉 ——
    命令会拼成 JOB-STALE，本用例失败。
    """
    window._current_job_id = "JOB-STALE"
    window._exec_rows = {
        ("h1", "d-1"): {
            "host_id": "h1",
            "device_id": "d-1",
            "state": "FAILED",
            "final_state": "FAILED",
            "error_code": "",
            "job_id": "JOB-CORRECT",
        }
    }

    entries = window._manual_entries_from_exec_rows()

    assert len(entries) == 1
    command = entries[0]["next_command"]
    assert "JOB-CORRECT" in command
    assert "JOB-STALE" not in command, (
        "建议命令拼的是过期的 _current_job_id —— 现场照着敲会打到错 Job"
    )


# ---------------------------------------------------------------------- #
# 关窗：主线程不再冻结
# ---------------------------------------------------------------------- #
class _FakeEvent:
    def __init__(self) -> None:
        self.accepted = False
        self.ignored = False

    def accept(self) -> None:
        self.accepted = True

    def ignore(self) -> None:
        self.ignored = True


class _RunningThread:
    def __init__(self) -> None:
        self.quit_called = False
        self.wait_called = False

    def isRunning(self) -> bool:
        return True

    def quit(self) -> None:
        self.quit_called = True

    def wait(self, _ms: int) -> bool:
        self.wait_called = True
        return False


def test_close_event_does_not_block_on_running_thread(window, monkeypatch) -> None:
    """有关窗确认时只请求取消 + 转轮询，不再主线程 thread.wait。"""
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    thread = _RunningThread()
    window._thread = thread  # type: ignore[assignment]
    window._worker = None
    polled: list[object] = []
    window._poll_close_until_finished = lambda t: polled.append(t)  # type: ignore[method-assign]

    event = _FakeEvent()
    window.closeEvent(event)

    assert thread.quit_called
    assert polled == [thread], "关窗没有转入轮询，仍在主线程阻塞等待"
    assert not thread.wait_called, "关窗仍调用 thread.wait —— 主线程会冻结到超时"
    assert event.ignored and not event.accepted
    assert window._closing is True


def test_close_event_accepts_when_nothing_is_running(window) -> None:
    """没有后台线程时照旧直接放行，并关掉缓存的 AppContext。"""
    dropped: list[bool] = []
    window._drop_ctx = lambda: dropped.append(True)  # type: ignore[method-assign]
    window._thread = None

    event = _FakeEvent()
    window.closeEvent(event)

    assert event.accepted and not event.ignored
    assert dropped, "_drop_ctx 没被调用：AppContext 泄漏"


def test_close_poll_closes_the_window_once_the_thread_exits(window, monkeypatch) -> None:
    """轮询到线程退出后要重新 close() 走 accept；超时才把窗口留下。"""
    state = {"running": True, "closed": False}

    class _Thread:
        def isRunning(self) -> bool:
            return state["running"]

    monkeypatch.setattr(window, "close", lambda: state.__setitem__("closed", True))

    window._poll_close_until_finished(_Thread())
    deadline = time.monotonic() + 2.0
    while not state["closed"] and time.monotonic() < deadline:
        state["running"] = False
        QApplication.processEvents()
        time.sleep(0.02)

    assert state["closed"], "线程退出后关窗轮询没有重新 close()"
