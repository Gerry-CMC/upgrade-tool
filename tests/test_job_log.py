"""§19.1 日志写侧接入 + 终态原因可见性。

背景（用户反馈"状态已阻断，日志文件中也未能看出具体原因"）：

* logstore 的写侧此前从未接入 —— ``logs/<job_id>/`` 永远是空目录，
  BLOCKED / ABORTED 的原因只落在 SQLite 事件流里，现场没有数据库客户端；
* ``_task_row``（GUI 展示行的唯一来源）不带 ``error_message``，
  界面即使想显示原因也无数据可显示。

本文件锁住三处修复：

1. :meth:`LogManager.write_job` 把"终态 + 错误码 + 原因"落到 ``job.log``；
2. :func:`gui.workers._task_row` 透传 ``error_message``；
3. 『任务执行』页服务器表：7 列（含 机器 IP），状态列 tooltip 与事件流带原因。

外加 **4. 执行期自动收集日志**：``TaskRunner`` 把每条远端命令按
``host_id`` / ``device_id`` 归类落盘（``host.log`` + 设备级 ``<stage>.log``），
这是日志页"按 IP 归类"在磁盘上的那一半。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

# 无头 Linux（CI / 沙箱）没有 DISPLAY，强制 offscreen 避免 Qt abort；
# Windows / macOS 与带显示的 Linux 桌面保持原平台，行为不变（几何断言与平台无关）。
if sys.platform == "linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytestmark = pytest.mark.failure_scenario


# ---------------------------------------------------------------------- #
# 1. LogManager.write_job —— job.log 落盘
# ---------------------------------------------------------------------- #
def test_write_job_lands_reason_in_job_log(tmp_path, settings_path) -> None:
    """一行 Job 级日志：错误码与中文原因都必须出现在文件里。"""
    from firmware_manager.config import load_settings
    from firmware_manager.constants import ErrorCode, TaskStage
    from firmware_manager.logstore import LogManager, LogRecord
    from firmware_manager.paths import Layout

    log = LogManager(layout=Layout(root=tmp_path), settings=load_settings(settings_path))
    record = LogRecord(
        timestamp=datetime.now(timezone.utc),
        job_id="JOB-TEST-0001",
        task_id="TASK-001",
        host_id="srv001",
        device_id="d-0000_3b_00_0",
        stage=TaskStage.STATE,
        error_code=ErrorCode.NO_SPACE,
        result="BLOCKED/BLOCKED",
        extra={"message": "预检未通过（NO_SPACE）：目标机 /tmp 可用空间不足"},
    )
    path = log.write_job(record)
    assert path.name == "job.log"
    text = path.read_text(encoding="utf-8")
    assert "NO_SPACE" in text
    assert "目标机 /tmp 可用空间不足" in text
    # 第二条追加而非覆盖（逐台闭环各落一行）。
    log.write_job(record)
    assert path.read_text(encoding="utf-8").count("error_code  : NO_SPACE") == 2


# ---------------------------------------------------------------------- #
# 2. _task_row 透传 error_message
# ---------------------------------------------------------------------- #
def test_task_row_carries_error_message() -> None:
    """GUI 展示行必须带终态原因，否则"已阻断"在界面上永远是哑巴。"""
    pytest.importorskip("PySide6", reason="gui.workers 依赖 Qt 信号基类")
    from gui.workers import _task_row

    task = SimpleNamespace(
        task_id="TASK-001",
        host_id="srv001",
        device_id="d-01",
        pci_address="0000:3b:00.0",
        current_version="6.14",
        target_version="2.10.0.6",
        state=SimpleNamespace(value="BLOCKED"),
        final_state=SimpleNamespace(value="BLOCKED"),
        error_code=SimpleNamespace(value="NO_SPACE"),
        error_message="预检未通过（NO_SPACE）：目标机 /tmp 可用空间不足",
    )
    row = _task_row(task)
    assert "NO_SPACE" in row["error_message"]
    assert row["final_state"] == "BLOCKED"


def test_task_row_error_message_defaults_empty() -> None:
    """模型没有该字段（老 Fake）也不能 KeyError。"""
    pytest.importorskip("PySide6", reason="gui.workers 依赖 Qt 信号基类")
    from gui.workers import _task_row

    row = _task_row(SimpleNamespace(task_id="T1", host_id="h", device_id="d"))
    assert row["error_message"] == ""


# ---------------------------------------------------------------------- #
# 3. 『任务执行』页 —— IP 列 / 型号列 / 状态原因 tooltip
# ---------------------------------------------------------------------- #
def test_execution_view_shows_ip_and_blocked_reason() -> None:
    """7 列布局：服务器 / 机器 IP / 产品型号 / 当前版本 / 目标版本 / 状态 / 进度。

    表头是**产品型号**而非"网卡型号"：现场按产品型号（如 3260-10i）称呼这些卡，
    该列取的是产品型号配置表里的名字，不是设备行上那串裸 ``厂商 / 型号``。

    阻断原因必须出现在两处：状态单元格 tooltip 与右侧事件流。
    """
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    # 全局唯一的 QApplication 常驻（不能 del：回收后再建 QWidget 会直接崩）。
    QApplication.instance() or QApplication([])

    w = MainWindow()
    w._refresh_execution_view(
        {
            "devices_total": 1,
            "devices": [
                {
                    "host_id": "h1",
                    "device_id": "d-01",
                    "state": "BLOCKED",
                    "stage_started_at": "2026-09-21T10:00:00Z",
                    "attempt": 0,
                    "error_code": "NO_SPACE",
                    "error_message": "预检未通过（NO_SPACE）：目标机 /tmp 可用空间不足",
                    "current_version": "6.14",
                    "target_version": "2.10.0.6",
                },
            ],
        }
    )
    table = w.execution_server_table
    headers = [table.horizontalHeaderItem(i).text() for i in range(table.columnCount())]
    assert headers == ["服务器", "机器 IP", "产品型号", "当前版本", "目标版本", "状态", "进度"]
    # 版本列取 Task 行实值，不再全 "—" 占位。
    assert table.item(0, 3).text() == "6.14"
    assert table.item(0, 4).text() == "2.10.0.6"
    state_item = table.item(0, 5)
    assert state_item.text() == "已阻断"
    assert "目标机 /tmp 可用空间不足" in state_item.toolTip()
    # 事件流同样带原因（不只 error_code 枚举名）。
    assert w.execution_event_list.count() == 1
    assert "目标机 /tmp 可用空间不足" in w.execution_event_list.item(0).text()


def test_execution_product_model_column_beats_the_narrow_status_column(ctx) -> None:
    """「产品型号」列必须比「进度」列宽 —— 型号是本表最长的信息，不能被挤成省略号。

    现场反馈"网卡型号表头不准确，应改为产品型号"+"字段宽度太宽，尽可能使产品型号显示完整"。
    产品型号取的是 ``config/products.yaml`` 里登记的名字（如 ``Linkdata 3260-10i``），
    列宽则让产品型号吃满剩余、状态/进度收窄。
    """
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import _TAB_EXECUTION, MainWindow

    QApplication.instance() or QApplication([])
    w = MainWindow()
    w._ctx = ctx  # 真上下文：产品型号要按设备 PCI ID 去配置表里查
    w.resize(1500, 900)
    w.show()
    w._goto_tab(_TAB_EXECUTION)
    # 拉伸列（产品型号）的宽度由布局在**实际尺寸**下算出，故必须先让布局跑一轮。
    for _ in range(3):
        QApplication.processEvents()
    w._refresh_execution_view(
        {
            "devices_total": 1,
            "devices": [
                {
                    "host_id": "srv-003",
                    "device_id": "d-0000_81_00_1",
                    "state": "SUCCESS",
                    "current_version": "2.8.0.8",
                    "target_version": "2.10.0.6",
                },
            ],
        }
    )
    for _ in range(3):
        QApplication.processEvents()
    table = w.execution_server_table
    model_w = table.columnWidth(2)
    progress_w = table.columnWidth(6)
    assert model_w > progress_w, f"产品型号列({model_w}) 应比进度列({progress_w}) 宽"
    # 本页横向还有富余时，型号列拿到的宽度要够放下"厂商 + 型号"。
    assert model_w >= 200, f"产品型号列太窄，会被截断：{model_w}"


def test_product_name_resolves_from_catalog_by_pci_id() -> None:
    """「产品型号」列取的是配置表里的型号名，优先按 PCI ID 命中。

    设备行上的 ``vendor / model`` 常带 OEM 前后缀（如 ``RAID Controller``），现场却
    按产品型号（``3260-10i``）称呼这些卡。PCI ID 由硬件直接上报，不受型号名字符串
    影响，是最强判据；表里查不到才退回 ``厂商 / 型号``（由调用方兜底）。
    """
    from types import SimpleNamespace

    from firmware_manager.catalog import ProductModel
    from gui.main import MainWindow

    product = ProductModel(
        model="3260-10i",
        vendor="Linkdata",
        device_type="raid",
        firmware_dir="raid/Linkdata/3260-10i",
        pci_ids=("1ff2:30a2",),
    )
    by_pci = SimpleNamespace(
        pci_vendor_id="1ff2", pci_device_id="30a2", vendor="Linkdata", model="RAID Controller"
    )
    assert MainWindow._product_name_for_device(by_pci, (product,)) == "3260-10i"

    # 没读到 PCI ID 时退化为"厂商 + 型号名"匹配（现场 lspci 只读发现的场景）。
    by_name = SimpleNamespace(
        pci_vendor_id=None, pci_device_id=None, vendor="Linkdata", model="3260-10i"
    )
    assert MainWindow._product_name_for_device(by_name, (product,)) == "3260-10i"

    # 表里没有的卡：返回空串，让调用方退回设备的「厂商 / 型号」。
    unknown = SimpleNamespace(pci_vendor_id="9999", pci_device_id="9999", vendor="X", model="Y")
    assert MainWindow._product_name_for_device(unknown, (product,)) == ""
    assert MainWindow._product_name_for_device(unknown, ()) == ""


# ---------------------------------------------------------------------- #
# 4. 「进度」列：必须是"到哪一步了"，不是尝试次数
# ---------------------------------------------------------------------- #
def test_execution_progress_column_is_not_always_zero() -> None:
    """『任务执行』页「进度」列必须随状态推进，而不是恒为 0。

    这一列原先渲染的是 ``attempt``（升级尝试次数），而它在**整个执行期间恒为 0**
    （只有 flash 重试才 +1）—— 用户看到的就是"任务执行页进度一直是 0"。
    列名叫"进度"，就得回答"这台到哪一步了"。
    """
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    w = MainWindow()
    w._refresh_execution_view(
        {
            "devices_total": 3,
            "devices": [
                {"host_id": "h1", "device_id": "d-1", "state": "PENDING", "attempt": 0},
                {"host_id": "h2", "device_id": "d-2", "state": "UPGRADING", "attempt": 0},
                {"host_id": "h3", "device_id": "d-3", "state": "SUCCESS", "attempt": 0},
            ],
        }
    )
    table = w.execution_server_table
    assert table.item(0, 6).text() == "0%", "等待中的设备进度应为 0%"
    assert table.item(1, 6).text() != "0%", "刷写中的设备进度不该还是 0%"
    assert table.item(2, 6).text() == "100%", "已成功的设备进度应为 100%"


def test_execution_progress_is_monotonic_along_the_main_chain() -> None:
    """主干链上的进度只增不减 —— 越往后越接近完成，终态才是 100%。

    回滚功能已停用（2026-09-29）：原先「回滚阶段进度不得低于 flash 之前」
    已无对应状态，改为直接校验主干链的单调性。
    """
    from gui.main import MainWindow

    chain = [
        "PENDING",
        "CONNECTING",
        "PREFLIGHT",
        "BACKUP",
        "UPLOADING",
        "UPLOAD_VERIFY",
        "UPGRADING",
        "REBOOT_PENDING",
        "VERIFYING",
    ]
    values = [MainWindow._exec_percent(state) for state in chain]
    assert values == sorted(values), values
    assert MainWindow._exec_percent("BLOCKED") == 100
    assert MainWindow._exec_percent("FAILED") == 100


def test_reboot_states_are_labelled_and_never_hit_100_until_verified() -> None:
    """重启期间显示「等待重启 / 重启中」、进度不满 100%，且**没到终态就不算完成**。

    用户口径：重启时状态显示"重启中"（不是"主机不可达"），进度不应为 100%，
    要等机器重启完、验证刷写成功才算完成。故这里钉两件事：

    * ``REBOOT_PENDING`` / ``REBOOTING`` / ``VERIFYING`` 的中文标签；
    * 所有**非终态**的进度都 < 100%（终态才 100%）。
    """
    from gui.main import MainWindow, _exec_state_label

    assert _exec_state_label("REBOOT_PENDING") == "等待重启"
    assert _exec_state_label("REBOOTING") == "重启中"
    assert _exec_state_label("WAIT_REBOOT") == "重启中"
    # 重启中绝不显示成"主机不可达"
    assert _exec_state_label("REBOOTING") != _exec_state_label("HOST_UNREACHABLE")
    assert _exec_state_label("VERIFYING") == "验证中"

    # 重启/验证期间不得满格；重启完验证通过（SUCCESS）才 100%
    for state in ("REBOOT_PENDING", "REBOOTING", "WAIT_REBOOT", "RECONNECT", "VERIFYING"):
        percent = MainWindow._exec_percent(state)
        assert percent < 100, f"{state} 未到终态却显示 {percent}%"
    assert MainWindow._exec_percent("SUCCESS") == 100


# ---------------------------------------------------------------------- #
# 4. 执行期自动收集：远端命令按 host_id / device_id 归类落盘
# ---------------------------------------------------------------------- #
def test_task_runner_writes_remote_logs_per_host_and_device(tmp_path, settings_path) -> None:
    """``TaskRunner._note_remote`` 必须把每条远端记录落到两个地方。

    * ``logs/<job>/<host_id>/host.log`` —— 按目标机（即 IP）归类的整机流水；
    * ``logs/<job>/<host_id>/<device_id>/<stage>.log`` —— 按设备 + 阶段细分的取证。

    注册表 `_STAGE_FILE` 里 ``STATE`` 映射到 ``job.log``，写进设备目录时会改名成
    ``state.log`` —— 断言这一条是为了锁住"设备级日志不会与 Job 级 ``job.log`` 撞名"。
    """
    from firmware_manager.config import load_settings
    from firmware_manager.constants import DeviceType, JobStatus, TaskStage
    from firmware_manager.core.executor.runner import TaskRunner
    from firmware_manager.core.models.device import Device
    from firmware_manager.core.models.host import Host
    from firmware_manager.core.models.job import UpgradeJob
    from firmware_manager.core.models.remote_event import RemoteRecord, RemoteRecordKind
    from firmware_manager.paths import Layout

    root = tmp_path
    layout = Layout(root=root)
    job_id = "JOB-20260923T101530-GERRY-PC-001"
    job = UpgradeJob(
        job_id=job_id,
        name="log-collection",
        created_by="tester",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=("srv-001",),
        status=JobStatus.RUNNING,
    )
    host = Host(id="srv-001", hostname="机柜A-01", address="172.17.229.55", username="root")
    device = Device(
        device_id="d-0000_3b_00_0",
        host_id="srv-001",
        device_type=DeviceType.RAID,
        vendor="broadcom",
        model="9440-8i",
        pci_address="0000:3b:00.0",
    )

    runner = TaskRunner(
        job=job,
        host=host,
        device=device,
        settings=load_settings(settings_path),
        state=None,  # 观察点会提前返回，落盘在它之前（迁移前这里正是断链所在）
        layout=layout,
    )

    record = RemoteRecord(
        at=datetime.now(timezone.utc).isoformat(),
        kind=RemoteRecordKind.RUN,
        command="/usr/sbin/storcli64 /c0 show version",
        return_code=0,
        output="FW Package      = 7.20\nController = 0",
    )
    runner._stage = TaskStage.UPGRADE
    runner._note_remote(record)

    host_log = layout.host_dir(job_id, "srv-001") / "host.log"
    device_log = layout.device_dir(job_id, "srv-001", device.device_id) / "upgrade.log"
    assert host_log.is_file(), "按 IP 归类的整机日志未产生"
    assert device_log.is_file(), "设备级阶段日志未产生"
    assert "storcli64" in host_log.read_text(encoding="utf-8")
    assert "FW Package      = 7.20" in device_log.read_text(encoding="utf-8")
    # 第二次写同一阶段应当是追加而非覆盖。
    runner._note_remote(
        RemoteRecord(
            at=datetime.now(timezone.utc).isoformat(),
            kind=RemoteRecordKind.RUN,
            command="/usr/sbin/storcli64 /c0 show",
            return_code=0,
            output="OK",
        )
    )
    assert device_log.read_text(encoding="utf-8").count("storcli64") == 2


def test_task_runner_without_layout_does_not_write_logs(tmp_path, settings_path) -> None:
    """``layout=None``（单测直接构造 Runner）时不落盘、也不抛 —— 行为与从前一致。"""
    from firmware_manager.config import load_settings
    from firmware_manager.constants import DeviceType
    from firmware_manager.core.executor.runner import TaskRunner
    from firmware_manager.core.models.device import Device
    from firmware_manager.core.models.host import Host
    from firmware_manager.core.models.job import UpgradeJob
    from firmware_manager.core.models.remote_event import RemoteRecord, RemoteRecordKind

    job = UpgradeJob(
        job_id="JOB-20260923T101530-GERRY-PC-002",
        name="no-layout",
        created_by="tester",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=("srv-001",),
    )
    runner = TaskRunner(
        job=job,
        host=Host(id="srv-001", hostname="h", address="10.0.0.1", username="root"),
        device=Device(
            device_id="d-1",
            host_id="srv-001",
            device_type=DeviceType.RAID,
            vendor="broadcom",
            model="9440-8i",
            pci_address="0000:3b:00.0",
        ),
        settings=load_settings(settings_path),
        state=None,
        layout=None,
    )
    assert runner._log_manager is None
    runner._note_remote(  # 不抛即为通过
        RemoteRecord(
            at=datetime.now(timezone.utc).isoformat(),
            kind=RemoteRecordKind.RUN,
            command="ls",
        )
    )
