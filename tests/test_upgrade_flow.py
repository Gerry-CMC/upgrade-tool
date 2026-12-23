"""主线四步的**接力关系**：① 扫描 → ② 计划 → ③ 传送 → ④ 执行。

V1.6 曾把「固件及工具传送」挪出一键升级，理由写的是"正式升级会自己把镜像逐台上传"——
那条理由只对**镜像**成立，对**厂商 CLI 不成立**：storcli64 / sas4ircu / ps3cli 不在
固件仓库里，执行期只能读目标机上已有的那份。于是"计划之后、执行之前"的那一步
被拿掉后，目标机没装工具时整批报 ``TOOL_MISSING``，而用户是在**已经点了执行**之后
才知道的。

本文件锁住四件事：

1. 传送在**计划之后**触发（送什么由计划的目标版本决定）；
2. 传送成功后自动接 ④ 执行；
3. 传送**失败时停下并说清原因**，不假装没事继续刷；
4. 第 ③ 步**根本没送出去**（没东西可传 / 目标机上没有该型号的设备）时同样停下 ——
   第 ④ 步依赖它铺过去的厂商 CLI（2026-09-28 现场反馈：选了 9560-16i、机上实际是
   9560-8i，弹窗点了 OK 之后仍然进了执行方式与刷写流程）。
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
    # 不起后台线程：本文件只看"谁接谁"，不看真 SSH。
    win._require_inventory = lambda: object()  # type: ignore[method-assign]
    win._enabled_hosts = lambda _ctx: []  # type: ignore[method-assign]
    # `_warn` 会弹**模态框**（`QMessageBox.warning`）—— 无头/CI 上会直接挂住用例。
    # 换成记录器，顺便让"到底报了什么"可断言。
    win._warns = []
    win._warn = lambda message: win._warns.append(str(message))  # type: ignore[method-assign]
    yield win
    # 用例可能起过真 QThread（`_run_worker`）——**必须收干净**，否则 QThread 在
    # 解释器销毁阶段仍活着会让进程直接挂死（症状是"用例全 PASSED，pytest 不退出"）。
    thread = win._thread
    if thread is not None and thread.isRunning():
        thread.quit()
        thread.wait(3000)


def test_auto_distribute_stops_when_nothing_could_be_sent(window) -> None:
    """第 ③ 步没送出去时：**停下**，不进第 ④ 步。

    这是 2026-09-28 现场反馈改掉的行为。旧口径是"没有可传的东西记一笔继续走"，
    于是一键升级会在"本次选中的型号在任何启用主机上都没有发现设备"的弹窗之后，
    仍然弹出执行方式并进入刷写流程 —— 而那批任务注定整批失败。
    """
    calls: list[str] = []
    window._wizard_distribute = lambda: False  # type: ignore[method-assign]
    window._on_upgrade = lambda: calls.append("upgrade")  # type: ignore[method-assign]
    window._auto_flash_pending_distribute = True
    window._auto_flash = True
    # 向导页自 2026-10-26 起没有输出框：结果统一在「日志」页。
    window._clear_log()

    window._maybe_auto_distribute()

    assert calls == [], "第 ③ 步没送出去就往下执行，会让整批任务注定失败"
    text = window.log_view.toPlainText()
    assert "在此停下" in text, "要明确说「停在这里」，而不是静默结束"
    assert "④" in text, "要说清停下的理由与第 ④ 步的依赖关系"
    assert window._auto_flash_pending_distribute is False, (
        "接力开关必须关掉，否则下一次**手动**点的传送跑完会自动开刷"
    )
    assert window._auto_flash is False


def test_auto_distribute_waits_for_the_worker_when_there_is_something_to_send(window) -> None:
    """有东西可传时：**不立刻往下走**，把接力交给传送 Worker 的回调。"""
    calls: list[str] = []
    window._wizard_distribute = lambda: True  # type: ignore[method-assign]
    window._on_upgrade = lambda: calls.append("upgrade")  # type: ignore[method-assign]

    window._maybe_auto_distribute()

    assert calls == [], "Worker 还没结束就往下执行，会把传送和刷写叠在一起"


def test_relay_is_bound_to_the_distribute_worker_not_a_global_flag(window) -> None:
    """接力回调必须**随传送 Worker 一起**登记，而不是靠一个全局标记。

    这条是本文件最重要的回归护栏。旧实现用 ``_auto_flash_after_distribute`` 这个
    全局标记来回答"要不要接力"，于是 :meth:`_on_thread_finished` 无法区分
    "谁的线程结束了" —— **扫描线程**退出时也会去调 `_on_flash_distribute_done`，
    而此时 :attr:`_last_distribute` 还是上一轮的旧值（或 ``None``），
    于是第 ③ 步还没开始就被判成"传送失败"，一键升级卡在同一句话上，
    第 ④ 步永远到不了。
    """
    from gui.workers import DistributeWorker

    # 一键升级标记打开时，_start_distribute 必须把接力绑到该 Worker 上
    window._auto_flash_pending_distribute = True
    worker = DistributeWorker(settings=None, hosts=[], items=(), remote_dir="/tmp/x")
    window._run_worker(worker, on_finished=window._on_flash_distribute_done)
    assert window._worker_finished_callback is not None, "接力没绑到 Worker 上"
    # 收尾：直接调 `_on_thread_finished`，不等真线程 —— 这里要断言的是"接力归属"，
    # 不是 Qt 线程调度。真线程会让用例变成秒级等待，且在慢 CI 上可能超时。
    window._thread = None
    window._worker_finished_callback = None

    # 而**不起传送**的线程（如扫描）退出时，回调必须是空的 ——
    # 否则扫描一结束就会去读旧的 _last_distribute。
    calls: list[str] = []
    window._on_upgrade = lambda: calls.append("upgrade")  # type: ignore[method-assign]
    window._last_distribute = None
    window._on_thread_finished()
    assert calls == [], "扫描线程退出不该触发传送 → 执行的接力"


def test_relay_reads_scan_payload_from_storage(window) -> None:
    """扫描接力由线程退出后**无参**调用，结果必须走 `_last_worker_payload`。

    `_on_scan_done` 以前靠 ``finished_ok`` 的信号参数拿到结果；现在它成了
    "线程专属接力"，回调点已经没有参数了。这里调用**真实的** `_on_scan_done()`
    （`_on_thread_finished` 就是这么调它的），只把真正起 Worker 的那步换成替身。
    """
    payload = {
        "ok": True,
        "device_rows": [],
        "failures": [],
        "raw_logs": [],
        "hosts": 0,
    }
    window._remember_worker_payload(payload)
    window._on_upgrade = lambda: None  # type: ignore[method-assign]  # 该分支用不到
    window._worker_finished_callback = window._on_scan_done

    window._on_thread_finished()  # 真实路径：无参调用接力

    assert window._last_worker_payload is payload, "结果要存在字段上供无参回调取用"
    assert window._scan_failures == [], "接力必须真的跑过（它会把失败的扫描逐条记下）"


def test_successful_distribution_chains_into_upgrade(window) -> None:
    """传送成功 → 自动接第 ④ 步。

    回调本身**不带参数**：``_worker_finished_callback`` 由 ``_on_thread_finished``
    无参调用，结果从 ``_last_distribute`` 读（见 :meth:`_on_distribute_done`）。
    """
    calls: list[str] = []
    window._on_upgrade = lambda: calls.append("upgrade")  # type: ignore[method-assign]
    window._last_distribute = {"ok": True, "failed_hosts": []}

    window._on_flash_distribute_done()

    assert calls == ["upgrade"]


def test_failed_distribution_stops_and_explains(window) -> None:
    """传送失败 → **停下**并说清"为什么这会让后面整批失败"。

    这是从 V1.6 收回来的取舍：静默跳过等于让用户在"已经点了执行"之后才发现
    目标机上根本没有厂商 CLI。
    """
    calls: list[str] = []
    window._on_upgrade = lambda: calls.append("upgrade")  # type: ignore[method-assign]
    window._last_distribute = {"ok": True, "failed_hosts": ["srv-002"]}
    window._clear_log()

    window._on_flash_distribute_done()

    assert calls == [], "传送有主机失败时不得继续执行"
    text = window.log_view.toPlainText()
    assert "srv-002" in text, "失败的主机必须点名"
    assert "TOOL_MISSING" in text, "要说清继续下去会怎样，而不是只说'失败了'"


def test_relay_callback_is_invoked_without_arguments(window) -> None:
    """``_worker_finished_callback`` 是无参调用 —— 回调签名不能要求 payload。

    这条是回归护栏：``_on_thread_finished`` 里写的是 ``callback()``，
    回调一旦声明成 ``(payload)`` 就会在 Worker 真正结束时抛 TypeError，
    而那个异常发生在 Qt 的线程收尾路径上，界面表现为"传送完成后就没动静了"。
    """
    import inspect

    signature = inspect.signature(window._on_flash_distribute_done)
    required = [
        name
        for name, param in signature.parameters.items()
        if param.default is inspect.Parameter.empty
        and param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    assert required == [], f"接力回调不能要求调用方传参，实际签名：{signature}"


def test_distribution_wiring_is_skipped_for_manual_use(window) -> None:
    """手动点「③ 固件及工具传送」时**不挂**接力回调（否则会莫名其妙自动开刷）。"""
    window._require_inventory = lambda: object()  # type: ignore[method-assign]
    window._enabled_hosts = lambda _ctx: []  # type: ignore[method-assign]
    window._auto_flash_pending_distribute = False
    assert window._wizard_distribute() is False  # 没有启用的主机 → 没东西可传
