"""日志/执行页写入的**吞吐护栏**（现场：点一键升级后切页签，界面卡顿无响应）。

现场现象与实测证据（2026-10-10，回放真实 Job
``JOB-20261009T044729-GERRY-PC-001/srv-004/host.log``，47 条远端记录 / 27832 行输出）：

| | 修复前 | 修复后 |
| --- | --- | --- |
| 回放总耗时（主线程被占满） | 15.18 s | 0.52 s |
| 单条记录最长阻塞 | **8442 ms** | 215 ms |

三条成因，逐条钉住：

1. **一条远端命令的整段输出被逐行写进视图** —— ``lsblk`` 启动盘探测实测 13989 行、
   ``ps3cli /call show all`` 2150 行。逐行 = 几千次 Qt 文档写入 + 光标移动。
2. **每次 ``appendPlainText`` 都触发 ``cursorPositionChanged`` → 详情面板重写** ——
   那不是用户在选行，却占了日志写入总耗时的 60%。
3. **``_bucket_of`` 每行重建并排序一次主机对照表** —— 14000 行上要 175 ms。

另外：``_execution_catalog_products`` 每次刷新都 ``load_catalog()`` 读一遍
``products.yaml``（实测 25 ms），而一次刷写要刷新上百次。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.failure_scenario

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

from PySide6.QtWidgets import QApplication  # noqa: E402

from gui.main import _LOG_COMMAND_RULE, MainWindow  # noqa: E402
from gui.presentation import _TAB_LOG, _TAB_WIZARD  # noqa: E402


def _window() -> MainWindow:
    QApplication.instance() or QApplication([])
    return MainWindow()


def _payload(*, host_id: str = "srv001", lines: int = 300, task_id: str = "TASK-001") -> dict:
    return {
        "stage": "lock",
        "stage_label": "设备锁",
        "host_id": host_id,
        "device_id": "d-1",
        "task_id": task_id,
        "kind": "RUN",
        "command": "for b in $(lsblk -ndo NAME,TYPE); do readlink -f /sys/block/$b; done",
        "output": "\n".join(
            f"/dev/sd{chr(97 + i % 26)}{i} -> 0000:41:00.{i % 2}" for i in range(lines)
        ),
        "return_code": 0,
        "error": "",
    }


# ---------------------------------------------------------------------- #
# 1. 一条远端命令只写一次视图
# ---------------------------------------------------------------------- #
def test_one_live_event_writes_the_view_a_handful_of_times_not_per_line() -> None:
    """300 行输出 → 视图写入次数应是"个位数"，不是 300。

    判据用"写入次数"，不是"耗时" —— 耗时断言在 CI 上会随机器抖动，次数不会。
    一条命令最多 4 次：分隔线 / 命令行 / 整段输出 / （失败时）失败原因。
    """
    w = _window()
    calls: list[str] = []
    w.log_view.appendPlainText = lambda text: calls.append(text)

    w._on_live_event(_payload(lines=300))

    assert len(calls) <= 4, f"300 行输出被拆成了 {len(calls)} 次视图写入：{calls[:3]}…"
    # 整段输出确实在**一次**写入里（不是被丢掉）。
    assert any(text.count("\n") >= 299 for text in calls), "整段输出没有被合并成一次写入"


def test_batched_output_keeps_every_line_and_its_prefix() -> None:
    """合并写入不得丢行、不得丢 ``[主机]`` 前缀（日志页按它分桶）。"""
    w = _window()
    w._host_labels["srv001"] = "10.0.0.11"
    w._log_buckets.clear()

    w._on_live_event(_payload(lines=120))

    view = w.log_view.toPlainText()
    for i in range(120):
        assert f"[10.0.0.11]   /dev/sd{chr(97 + i % 26)}{i} -> 0000:41:00.{i % 2}" in view
    assert _LOG_COMMAND_RULE in view
    assert " · $ for b in $(lsblk" in view
    # 分桶也一条不落。
    assert len(w._log_buckets["srv001"]) == 120 + 2


def test_tail_output_is_also_written_once() -> None:
    """增量输出（``TAIL``）走另一条分支，同样必须合并。"""
    w = _window()
    calls: list[str] = []
    w.log_view.appendPlainText = lambda text: calls.append(text)

    payload = _payload(lines=200)
    payload["kind"] = "TAIL"
    w._on_live_event(payload)

    assert len(calls) == 1, f"TAIL 输出被拆成了 {len(calls)} 次写入"


# ---------------------------------------------------------------------- #
# 2. 程序写日志不得重写详情面板；用户选行照旧生效
# ---------------------------------------------------------------------- #
def test_programmatic_appends_do_not_rewrite_the_detail_panel() -> None:
    """``appendPlainText`` 引起的光标移动不是"选中一行"。

    修复前：每写一行日志就把 ``log_detail`` 整体 ``setPlainText`` 一次
    （实测占日志写入总耗时 60%）。

    ⚠️ 判据必须是**调用次数**，不能在替身里 ``pytest.fail``：槽函数是经 Qt 信号
    调进来的，PySide6 会把异常打印到 stderr 后**吞掉**，用例照样"通过"（假绿灯）。
    """
    w = _window()
    calls: list[str] = []
    w.log_detail.setPlainText = lambda text: calls.append(text)

    w._on_live_event(_payload(lines=200))
    w._log("普通一行")

    assert calls == [], f"程序写入日志时重写了 {len(calls)} 次详情面板"


def test_a_real_selection_still_fills_the_detail_panel() -> None:
    """反向护栏：用户真的选中一行时，详情面板必须照旧更新。

    没有这条，"挡掉程序性光标变化"就可能退化成"详情面板彻底不工作"。
    """
    w = _window()
    w._log("第一行")
    w._log("第二行要显示在详情面板")
    assert w.log_detail.toPlainText() == "", "程序写入不该填详情面板"

    cursor = w.log_view.textCursor()
    # 移到**最后一行行首**：与"追加后光标停在文末"不同，是一次真实的位置变化。
    cursor.setPosition(w.log_view.document().lastBlock().position())
    w.log_view.setTextCursor(cursor)  # 模拟用户点选

    assert "第二行要显示在详情面板" in w.log_detail.toPlainText()


# ---------------------------------------------------------------------- #
# 3. 分桶对照表一次调用只算一次
# ---------------------------------------------------------------------- #
def test_host_token_table_is_built_once_per_log_call() -> None:
    """``_bucket_of`` 允许复用预计算的对照表 —— 否则 14000 行要排序 14000 次。"""
    w = _window()
    w._host_labels.update({f"srv-{i:03d}": f"10.0.0.{i}" for i in range(1, 30)})

    calls: list[int] = []
    original = w._host_tokens
    w._host_tokens = lambda: (calls.append(1), original())[1]

    w._log("\n".join(f"[10.0.0.{i % 29 + 1}] 输出第 {i} 行" for i in range(500)))

    assert len(calls) == 1, f"500 行调用了 {len(calls)} 次 _host_tokens"


def test_bucket_lookup_still_works_with_the_shared_table() -> None:
    """复用对照表不得改变归类结果：带该机 IP 的行照旧归到那台机器的桶。"""
    w = _window()
    w._host_labels["srv001"] = "10.0.0.11"
    w._log_buckets.clear()
    w._log("[10.0.0.11] 这台机器的日志")
    w._log("[10.0.0.11] 同一台机器的第二行")

    assert len(w._log_buckets["srv001"]) == 2
    assert w._bucket_of("[10.0.0.11] x") == "srv001"


# ---------------------------------------------------------------------- #
# 4. 搜索命中索引在合并写入后仍指向正确的行
# ---------------------------------------------------------------------- #
def test_search_hits_point_at_the_matching_lines_after_batching() -> None:
    """合并写入后命中块号 = 本批首块 + 批内偏移 —— 算错就会"跳转到别的行"。"""
    w = _window()
    w.log_search.setText("命中我")
    w._log("无关行一\n命中我这一行\n无关行二\n再命中我一次")

    hits = w._log_hits
    assert len(hits) == 2, f"命中索引错了：{hits}"
    document = w.log_view.document()
    for block in hits:
        assert "命中我" in document.findBlockByNumber(block).text()


# ---------------------------------------------------------------------- #
# 5. products.yaml 不再每次刷新都读一遍
# ---------------------------------------------------------------------- #
def test_execution_catalog_is_read_from_disk_once_per_content_version() -> None:
    """``_execution_catalog_products`` 每次刷新都调，读盘必须缓存（按 mtime + 大小）。"""
    import firmware_manager.catalog as catalog_module

    w = _window()
    path = w._catalog_path()
    if not path.is_file():
        pytest.skip("没有可用的 products.yaml")

    reads: list[object] = []
    real = catalog_module.load_catalog

    def spy(p):
        reads.append(p)
        return real(p)

    catalog_module.load_catalog = spy
    try:
        for _ in range(5):
            w._execution_catalog_products()
    finally:
        catalog_module.load_catalog = real

    assert len(reads) == 1, f"同一份配置表被读了 {len(reads)} 次"


def test_execution_catalog_cache_invalidates_when_the_file_changes() -> None:
    """缓存键含 mtime —— 用户改完配置表，下一次刷新必须重新读盘。"""
    import os
    import time

    import firmware_manager.catalog as catalog_module

    w = _window()
    path = w._catalog_path()
    if not path.is_file():
        pytest.skip("没有可用的 products.yaml")

    reads: list[object] = []
    real = catalog_module.load_catalog

    def spy(p):
        reads.append(p)
        return real(p)

    catalog_module.load_catalog = spy
    try:
        w._execution_catalog_products()  # 第 1 次：读盘
        w._execution_catalog_products()  # 第 2 次：命中缓存
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        time.sleep(0.01)
        w._execution_catalog_products()  # 第 3 次：mtime 变了 → 重读
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    finally:
        catalog_module.load_catalog = real

    assert len(reads) == 2, f"缓存未按 mtime 失效：读盘 {len(reads)} 次（期望 2）"


# ---------------------------------------------------------------------- #
# 4. 增量写作面：没人看的页不渲染，切回来补齐
# ---------------------------------------------------------------------- #
def _goto(w: MainWindow, name: str) -> None:
    for index in range(w.tabs.count()):
        if w.tabs.tabText(index) == name:
            w.tabs.setCurrentIndex(index)
            QApplication.processEvents()
            return
    raise AssertionError(f"没有这个页签：{name}")


def test_hidden_log_page_skips_the_view_and_catches_up_when_shown() -> None:
    """日志页不是当前页时**不渲染视图**；切回来必须整份补齐，一行都不少。

    为什么必须有这条：批量升级（几十台设备）时日志页多半不是当前页，而每条远端命令
    仍会往视图里写三批文本；视图到 `_LOG_VIEW_MAX_BLOCKS` 封顶后每次追加都要淘汰
    旧块 —— 实测封顶后 **2.1 ms/条命令**，几十台设备一次执行就是秒级的主线程占用
    （2026-10-28 实测：这一项 + 命令列表滚动合计占主线程开销的 90%）。
    """
    w = _window()
    w._host_labels["srv001"] = "10.0.0.11"
    w.resize(1200, 800)
    w.show()
    try:
        _goto(w, _TAB_WIZARD)
        assert not w.log_view.isVisible(), "前置条件不成立：日志页当前可见"

        before = w.log_view.blockCount()
        w._on_live_event(_payload(host_id="srv001", lines=120))

        assert w._log_view_stale is True, "日志页不可见却仍即时渲染了视图"
        assert w.log_view.blockCount() == before, "隐藏期间往视图里写了内容"

        _goto(w, _TAB_LOG)

        assert w._log_view_stale is False, "切回日志页没有补渲染"
        view = w.log_view.toPlainText()
        for i in range(120):
            assert f"/dev/sd{chr(97 + i % 26)}{i} -> 0000:41:00.{i % 2}" in view, "补渲染漏行"
        assert _LOG_COMMAND_RULE in view
        # 分桶（权威存储）在隐藏期间一条不落 —— 视图可以推迟，数据不可以。
        assert len(w._log_buckets["srv001"]) == 120 + 2
    finally:
        w.close()
