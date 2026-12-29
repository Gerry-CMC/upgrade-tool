"""驱动任务（``DRV-*``）日志在界面上的可见性。

钉住三件现场踩过的事：

1. ``gui/driver_history.py::driver_job_buckets`` 能读驱动任务目录的**扁平**
   ``<host>__<vendor>_<module>.log`` + ``result.json``（固件 Job 没有 job.log /
   host.log —— 旧实现选 DRV-* 是一片空白）；
2. 历史回看把同步进日志分桶（``merge_driver_job_logs`` 经
   ``_load_history_job`` → ``_load_history_events`` 挂上）；
3. 驱动页签 ``_on_done`` 把结果 / 失败原因**同时**写本页签日志框与主窗口
   「日志」页签（用户反馈「日志界面没有任何打印输出」）。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gui.driver_history import GLOBAL_BUCKET, driver_job_buckets

_JOB_ID = "DRV-20261225T080808-T-001"

_RESULT = {
    "driver_job_id": _JOB_ID,
    "vendors": ["linkdata"],
    "task_count": 1,
    "tasks": [
        {
            "host_id": "srv-004",
            "vendor": "linkdata",
            "module": "ps3stor",
            "action": "INSTALL",
            "result": "FAILED",
            "code": "INSTALL_FAILED",
            "installed_version": None,
            "target_version": "2.10.0.10",
            "loaded": False,
            "reboot_required": False,
            "message": "安装命令失败（rc=1）：sudo：需要密码\n第二行细节\n",
        }
    ],
}


def _write_driver_job(root: Path) -> Path:
    job_dir = root / "logs" / _JOB_ID
    job_dir.mkdir(parents=True)
    (job_dir / "srv-004__linkdata_ps3stor.log").write_text(
        "[16:08:09] 上传 ps3stor.rpm → /tmp/fwmanager/x/srv-004/ps3stor.rpm\n"
        "[16:08:09] 安装 sudo -n rpm -Uvh /tmp/fwmanager/x/srv-004/ps3stor.rpm\n"
        "[16:08:09] 安装 rc=1\n"
        "sudo：需要密码\n",
        encoding="utf-8",
    )
    (job_dir / "result.json").write_text(json.dumps(_RESULT, ensure_ascii=False), encoding="utf-8")
    return job_dir


# ---------------------------------------------------------------------- #
# 1. 纯数据：目录 → 分桶
# ---------------------------------------------------------------------- #
def test_flat_log_buckets_by_host_prefix(tmp_path: Path) -> None:
    job_dir = _write_driver_job(tmp_path)
    buckets = driver_job_buckets(job_dir)
    assert "srv-004" in buckets
    rows = buckets["srv-004"]
    assert any("sudo -n rpm -Uvh" in body for _stamp, body in rows)
    # 时间戳继承：`[16:08:09]` 之后的无戳续行（sudo 输出）沿用上一个时间
    assert rows[-1][0] == "16:08:09"
    assert rows[-1][1].startswith("[srv-004__linkdata_ps3stor.log] ")


def test_result_json_tasks_are_summarised_into_global_bucket(tmp_path: Path) -> None:
    job_dir = _write_driver_job(tmp_path)
    rows = driver_job_buckets(job_dir)[GLOBAL_BUCKET]
    text = "\n".join(body for _stamp, body in rows)
    assert f"[驱动任务] {_JOB_ID}：任务 1 条" in text
    assert "[结果] srv-004 linkdata/ps3stor INSTALL → FAILED（INSTALL_FAILED）" in text
    assert "sudo：需要密码" in text
    assert "第二行细节" in text  # 多行原因逐行展开，不丢


def test_missing_result_json_still_yields_log_rows(tmp_path: Path) -> None:
    job_dir = tmp_path / "logs" / _JOB_ID
    job_dir.mkdir(parents=True)
    (job_dir / "srv-001__x_mod.log").write_text("[10:00:00] 安装 rc=0\n", encoding="utf-8")
    buckets = driver_job_buckets(job_dir)
    assert list(buckets) == ["srv-001"]
    assert GLOBAL_BUCKET not in buckets


def test_global_bucket_constant_matches_presentation() -> None:
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from gui.presentation import _LOG_GLOBAL

    assert GLOBAL_BUCKET == _LOG_GLOBAL


# ---------------------------------------------------------------------- #
# 2. 日志行：失败/阻断行抬成一行可读文本
# ---------------------------------------------------------------------- #
def test_row_problem_line_marks_failed_and_skipped_rows() -> None:
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from gui.driver_tab import _row_problem_line

    failed = (
        "srv-004",
        "linkdata",
        "ps3stor",
        "el9-x86_64",
        "-",
        "2.10.0.10",
        "INSTALL",
        "FAILED（安装失败）",
        "安装命令失败（rc=1）：sudo：需要密码\nusage: sudo ...",
    )
    line = _row_problem_line(failed)
    assert line is not None
    assert "srv-004" in line and "ps3stor" in line
    assert line.endswith("｜安装命令失败（rc=1）：sudo：需要密码")  # 只有首行、被截断的完整原因也在

    blocked = (
        "srv-004",
        "linkdata",
        "ps3stor",
        "el9-x86_64",
        "-",
        "-",
        "SKIP（该主机上存在该厂商未登记的产品卡）",
        "-",
        "该主机上存在该厂商未登记的产品卡",
    )
    assert _row_problem_line(blocked) is not None

    ok_row = (
        "srv-004",
        "linkdata",
        "ps3stor",
        "el9-x86_64",
        "1.0",
        "1.0",
        "INSTALL",
        "INSTALLED（成功）",
        "安装完成",
    )
    assert _row_problem_line(ok_row) is None


def test_merge_skips_firmware_style_job_dir(tmp_path: Path) -> None:
    """固件 Job 目录（job.log）不归驱动历史读法管 —— 否则日志页会多出一份 ``[job.log]`` 副本。"""
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from gui.driver_history import merge_driver_job_logs

    job_dir = tmp_path / "logs" / "JOB-20261003T061531-T-001"
    job_dir.mkdir(parents=True)
    (job_dir / "job.log").write_text(
        "[2026-10-03T06:15:31+00:00] STATE TASK-001 result: SUCCESS\n", encoding="utf-8"
    )
    (job_dir / "srv-003").mkdir()
    (job_dir / "srv-003" / "host.log").write_text("[x] UPGRADE TASK-001\n", encoding="utf-8")
    fake = SimpleNamespace(_log_buckets={}, _host_labels={}, _log_vendor_mask=None)
    assert merge_driver_job_logs(fake, job_dir) == 0
    assert fake._log_buckets == {}


# ---------------------------------------------------------------------- #
# 3. 主窗口历史回看：DRV-* 目录进「日志」页
# ---------------------------------------------------------------------- #
class _FakeLayout:
    """只给 ``_load_history_job`` 用到的三个成员（同 ``test_dashboard_jobs_table``）。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    def job_dir(self, job_id: str) -> Path:
        return self.root / "logs" / job_id

    def job_log(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "job.log"


@pytest.fixture
def window():
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    return MainWindow()


def test_history_view_reads_driver_job_dir(window, tmp_path: Path) -> None:
    job_dir = _write_driver_job(tmp_path)
    window._ctx = SimpleNamespace(
        layout=_FakeLayout(tmp_path),
        repo=SimpleNamespace(tasks_of_job=lambda job_id: []),
    )
    window._load_history_job(_JOB_ID)
    window._render_log_view()
    text = window.log_view.toPlainText()
    assert "sudo -n rpm -Uvh" in text
    assert "[结果] srv-004 linkdata/ps3stor INSTALL → FAILED（INSTALL_FAILED）" in text
    assert "sudo：需要密码" in text
    assert job_dir.name in text


# ---------------------------------------------------------------------- #
# 4. 驱动页签：结果/失败原因同时进主「日志」页
# ---------------------------------------------------------------------- #
def test_on_done_broadcasts_failure_reason_to_main_log(window) -> None:
    tabs = [window.tabs.tabText(i) for i in range(window.tabs.count())]
    page = window.tabs.widget(tabs.index("驱动"))
    row = (
        "srv-004",
        "linkdata",
        "ps3stor",
        "el9-x86_64",
        "-",
        "2.10.0.10",
        "INSTALL",
        "FAILED（安装失败）",
        "安装命令失败（rc=1）：sudo：需要密码",
    )
    page._on_done(
        {
            "ok": True,
            "rows": [row],
            "vendors": ["linkdata"],
            "job_id": _JOB_ID,
            "summary": f"驱动任务 {_JOB_ID}：安装 0，失败 1，跳过 0（产物见 logs/{_JOB_ID}/）",
        }
    )
    assert "sudo：需要密码" in page.driver_log.toPlainText()
    assert _JOB_ID in page.driver_log.toPlainText()
    live_lines = [body for bucket in window._live_log_buckets.values() for _stamp, body in bucket]
    joined = "\n".join(live_lines)
    assert "sudo：需要密码" in joined, joined[-500:]
    assert f"驱动任务 {_JOB_ID}：安装 0，失败 1" in joined
    assert f"历史 Job：{_JOB_ID}" in joined


# ---------------------------------------------------------------------- #
# 5. 驱动页签：详细流水**实时**进主「日志」页（连接/上传/安装/校验/重启逐行）
# ---------------------------------------------------------------------- #
def _driver_page(window):
    tabs = [window.tabs.tabText(i) for i in range(window.tabs.count())]
    return window.tabs.widget(tabs.index("驱动"))


def _live_bodies(window, bucket: str) -> list[str]:
    return [body for _stamp, body in window._live_log_buckets.get(bucket, ())]


def test_driver_detail_lines_prefix_every_line_with_host_token() -> None:
    """纯函数：每行都带 ``[主机]`` 前缀，续行缩进两格（主日志逐行分桶 + 命令过滤口径）。"""
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from gui.driver_tab import _driver_log_lines

    lines = _driver_log_lines(
        "172.17.234.150", "172.17.234.150", "上传", "ps3stor.rpm → /tmp/x\n续行一"
    )
    assert lines == [
        "[172.17.234.150] 驱动·上传　172.17.234.150  ps3stor.rpm → /tmp/x",
        "[172.17.234.150]   续行一",
    ]


def test_live_driver_detail_prints_command_block_into_host_bucket(window) -> None:
    """安装命令 + ``rc=0`` 合成固件同形的命令块，整段落进该主机桶（不落 (全局)）。"""
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from gui.presentation import _LOG_COMMAND_RULE

    window._host_labels = {"srv-004": "172.17.234.150"}
    page = _driver_page(window)
    page._on_log(
        {
            "time": "12:05:30",
            "host_id": "srv-004",
            "stage": "连接",
            "text": "SSH 连接 172.17.234.150:22",
        }
    )
    page._on_log(
        {
            "time": "12:05:31",
            "host_id": "srv-004",
            "stage": "安装",
            "text": "sudo -n rpm -Uvh --force --nodeps /tmp/x/ps3stor.rpm",
        }
    )
    # rc 那一行来之前，命令行**不**单独打（否则结论词拿不到退出码）
    assert not any("sudo -n rpm" in body for body in _live_bodies(window, "srv-004"))

    page._on_log(
        {
            "time": "12:06:09",
            "host_id": "srv-004",
            "stage": "安装",
            "text": "rc=0\ndracut: 处理模块\n\nps3stor-2.10.0.10 ###",
        }
    )
    bodies = _live_bodies(window, "srv-004")
    assert "[172.17.234.150] 驱动·连接　172.17.234.150  SSH 连接 172.17.234.150:22" in bodies
    assert f"[172.17.234.150] {_LOG_COMMAND_RULE}" in bodies
    assert (
        "[172.17.234.150] 驱动·安装　172.17.234.150　成功 · $ "
        "sudo -n rpm -Uvh --force --nodeps /tmp/x/ps3stor.rpm"
    ) in bodies
    assert "[172.17.234.150]   dracut: 处理模块" in bodies
    assert "[172.17.234.150]   ps3stor-2.10.0.10 ###" in bodies
    # 续行留在主机桶里：没主机前缀就会掉进 (全局)，一台机器的流水被拆散
    assert "dracut" not in "\n".join(_live_bodies(window, GLOBAL_BUCKET))
    assert "sudo -n rpm -Uvh" in window.log_view.toPlainText()


def test_live_driver_command_line_resolves_detail_panel(window) -> None:
    """点日志页那条驱动命令行，详情面板给出结论与输出（不是「不对应任何远端命令输出」）。"""
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    window._host_labels = {"srv-004": "172.17.234.150"}
    page = _driver_page(window)
    page._on_log(
        {"host_id": "srv-004", "stage": "安装", "text": "sudo -n rpm -Uvh /tmp/x/ps3stor.rpm"}
    )
    page._on_log({"host_id": "srv-004", "stage": "安装", "text": "rc=1\nsudo：需要密码"})
    line = (
        "[12:06:09] [172.17.234.150] 驱动·安装　172.17.234.150　退出码 1 · $ "
        "sudo -n rpm -Uvh /tmp/x/ps3stor.rpm"
    )
    detail = window._log_detail_text(line)
    assert "结论：退出码 1" in detail
    assert "sudo：需要密码" in detail
    assert "不对应任何远端命令输出" not in detail


def test_driver_detail_lines_fall_under_command_only_filter(window) -> None:
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from gui.presentation import _LOG_COMMAND_RULE

    assert window._is_command_log_line(
        "[12:00:00] [172.17.234.150] 驱动·安装　172.17.234.150　成功 · $ sudo -n rpm -Uvh x"
    )
    assert window._is_command_log_line("[12:00:00] [172.17.234.150]   dracut: 处理模块")
    assert window._is_command_log_line(f"[12:00:00] [172.17.234.150] {_LOG_COMMAND_RULE}")
    # 过程说明行不算命令输出
    assert not window._is_command_log_line(
        "[12:00:00] [172.17.234.150] 驱动·连接　172.17.234.150  SSH 连接 172.17.234.150:22"
    )


def test_driver_pending_command_flushed_when_rc_never_arrives(window) -> None:
    """安装抛异常 → 命令没等到 ``rc=`` 也不能丢：换阶段时先补打命令行本身。"""
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    window._host_labels = {"srv-004": "172.17.234.150"}
    page = _driver_page(window)
    page._on_log(
        {"host_id": "srv-004", "stage": "安装", "text": "sudo -n rpm -Uvh /tmp/x/ps3stor.rpm"}
    )
    page._on_log({"host_id": "srv-004", "stage": "异常", "text": "RuntimeError: 连接断了"})
    bodies = _live_bodies(window, "srv-004")
    assert (
        "[172.17.234.150] 驱动·安装　172.17.234.150 · $ sudo -n rpm -Uvh /tmp/x/ps3stor.rpm"
    ) in bodies
    assert "[172.17.234.150] 驱动·异常　172.17.234.150  RuntimeError: 连接断了" in bodies
