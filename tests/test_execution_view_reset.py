"""『任务执行』页在**新一轮执行**开始时必须重来 —— 不残留上一次 Job 的列表。

现场（2026-10-05）：连跑两次一键升级。第二次**正在执行**期间，『任务执行』页显示的
仍是上一次那 3 台（全部「升级成功 100%」），当前这次的 2 台（REBOOT_PENDING）
根本看不到。对照现场工作区可逐字复核：上一次 Job 的 ``logs/<JOB>/progress.json``
恰好是 3 台全 SUCCESS，且 ``current_version`` / ``target_version`` 为空（界面上是「—」）。

根因是**两条**合谋，缺一条都不会出这个症状：

1. ``JobSnapshotWorker`` 是**上一轮 Job 收口时**启动的（``_start_snapshot_polling``），
   它轮询的 ``logs/<JOB>/progress.json`` 一旦写下就**一直躺在磁盘上** —— 定时器不停，
   它每 ``refresh_interval``（默认 2 秒）就把**上一轮 Job** 的设备行重新灌进页面；
   而新一轮的 Job 级 ``progress.json`` 要等 ``finalize_job`` 收口才产生；
2. ``_on_snapshot`` 无条件采信快照，不区分它属于哪一轮。

于是整个执行期间（一台卡刷写几分钟、期间几乎没有状态推进）页面上看到的
一直是上一次的列表。修法：① 新一轮开始（扫描）时 ``_reset_execution_view()``
（停轮询 + 清页面）；② 执行进行中 ``_on_snapshot`` 一律不采信。
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")


# ---------------------------------------------------------------------- #
# 夹具：一个不带真主机的 MainWindow
# ---------------------------------------------------------------------- #
@pytest.fixture()
def window():
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    win = MainWindow()
    win._require_inventory = lambda: object()  # type: ignore[method-assign]
    win._enabled_hosts = lambda _ctx: []  # type: ignore[method-assign]
    # `_warn` 会弹**模态框**（`QMessageBox.warning`）—— 无头/CI 上会直接挂住用例。
    win._warn = lambda message: None  # type: ignore[method-assign]
    yield win


def _old_row() -> dict:
    """上一轮 Job 的一行（现场 progress.json 的形状：终态成功、版本列为空）。"""
    return {
        "task_id": "TASK-001",
        "host_id": "srv-005",
        "device_id": "d-0000_38_00_0-P020102100000013",
        "state": "SUCCESS",
        "final_state": "SUCCESS",
        "current_version": "",
        "target_version": "",
    }


def _old_snapshot() -> dict:
    """上一轮 Job 的 ``progress.json`` 内容（现场 3 台全成功、版本为空）。"""
    rows = [_old_row()]
    return {
        "schema_version": 1,
        "job_id": "JOB-20261005T031609-GERRY-PC-001",
        "devices_total": len(rows),
        "finished": len(rows),
        "in_progress": 0,
        "devices": rows,
        "manual_actions": [],
    }


def _start_polling(win, job_id: str = "JOB-OLD"):
    """起一个真 ``JobSnapshotWorker``（真 QTimer）—— 本文件要验的就是"它停没停"。"""
    from gui.workers import JobSnapshotWorker

    worker = JobSnapshotWorker(layout=None, job_id=job_id, interval_ms=2000)
    worker.start()
    win._snapshot_worker = worker
    return worker


# ---------------------------------------------------------------------- #
# ① 新一轮开始：停掉遗留轮询 + 清空页面
# ---------------------------------------------------------------------- #
def test_new_cycle_stops_the_previous_snapshot_polling(window) -> None:
    """上一轮 Job 的快照轮询必须在**新一轮开始时**停掉。

    不停的话它每 2 秒就把旧 Job 的行灌回页面 —— 这是现场症状的第一条成因。
    """
    worker = _start_polling(window)
    assert worker._timer.isActive(), "前置条件：轮询应当已经跑起来"

    window._reset_execution_view()

    assert not worker._timer.isActive(), (
        "上一轮 Job 的快照轮询没停 —— 它每 2 秒就会把上一次的列表灌回『任务执行』页"
    )


def test_new_cycle_clears_the_execution_page(window) -> None:
    """页面与累加器一起清：只清其中一个会串台（上一次的行还在、事件流却空了）。"""
    window._on_exec_roster([_old_row()])
    assert window.execution_server_table.rowCount() == 1, "前置条件：先把旧行铺进去"

    window._reset_execution_view()

    assert window.execution_server_table.rowCount() == 0, "『任务执行』页没清干净"
    assert window._exec_rows == {}, "逐设备累加器没清 —— 下一次重画还会把它带回来"


# ---------------------------------------------------------------------- #
# ② 核心回归：执行进行中，旧快照不许画到页面上
# ---------------------------------------------------------------------- #
def test_stale_snapshot_cannot_repaint_the_page_during_the_new_run(window) -> None:
    """**本文件最重要的一条**：新一轮已经在跑时，上一轮 Job 的快照不许采信。

    负向验证：把 ``_on_snapshot`` 开头那段 ``if self._run_started_at is not None:
    return`` 删掉 → 本用例立刻红（页面被旧 Job 的 3 行灌满），即现场原症状。
    """
    window._on_exec_roster([_old_row()])
    window._reset_execution_view()
    window._run_started_at = 1.0  # 新一轮已经开始（`_on_upgrade` 里置的值）

    window._on_snapshot(_old_snapshot())

    assert window.execution_server_table.rowCount() == 0, (
        "执行进行中仍采信了上一轮 Job 的快照 —— 页面显示的会是上一次的列表"
    )
    assert window._exec_rows == {}, "旧快照把累加器也写回来了"


def test_snapshot_is_still_applied_once_the_run_is_over(window) -> None:
    """反向对照：执行收口后快照照常渲染（Job 结束后看最终结果靠它）。"""
    seen: list[dict] = []
    window._refresh_execution_view = lambda payload: seen.append(payload)  # type: ignore[method-assign]
    window._run_started_at = None

    window._on_snapshot(_old_snapshot())

    assert len(seen) == 1, "收口后的快照必须照常渲染，别把这条链路一起掐掉"


def test_empty_snapshot_is_ignored(window) -> None:
    """空快照（新一轮的 ``progress.json`` 还没产生）依旧直接返回。"""
    seen: list[dict] = []
    window._refresh_execution_view = lambda payload: seen.append(payload)  # type: ignore[method-assign]
    window._run_started_at = None

    window._on_snapshot({})

    assert seen == []


# ---------------------------------------------------------------------- #
# ③ 入口接线：① 扫描 = 新一轮的开始
# ---------------------------------------------------------------------- #
def test_scan_starts_a_new_cycle(window) -> None:
    """点「① 扫描设备」就是新一轮的开始 —— 页面重置 + 遗留轮询停掉。

    一键升级的 ① 也是同一个入口（``_wizard_flash`` → ``_on_scan``），
    所以这一条同时覆盖"执行新的一键升级"这条现场路径。
    """
    import gui.main as gm

    worker = _start_polling(window)
    window._on_exec_roster([_old_row()])
    assert window.execution_server_table.rowCount() == 1

    started: list[object] = []

    class _StubSignal:
        def connect(self, *_args, **_kwargs) -> None:
            pass

    class _StubScanWorker:
        # `_on_scan` 会 connect 这三个信号 —— 缺一个就是 AttributeError。
        host_progress = _StubSignal()
        progress = _StubSignal()
        failed = _StubSignal()

        def __init__(self, **_kwargs) -> None:
            pass

    window._enabled_hosts = lambda _ctx: [object()]  # type: ignore[method-assign]
    window._chosen_products = lambda: ()  # type: ignore[method-assign]
    window._run_worker = lambda w, **kw: started.append(w)  # type: ignore[method-assign]
    original = gm.ScanWorker
    gm.ScanWorker = _StubScanWorker  # type: ignore[assignment]
    try:
        window._on_scan()
    finally:
        gm.ScanWorker = original  # type: ignore[assignment]

    assert started, "前置条件：扫描线程应当已起（否则这条用例没验到东西）"
    assert window.execution_server_table.rowCount() == 0, "① 扫描没有把上一轮的列表清掉"
    assert not worker._timer.isActive(), "① 扫描没有停掉上一轮的快照轮询"
