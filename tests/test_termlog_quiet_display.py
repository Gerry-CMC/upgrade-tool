"""``show termlog`` 的整段输出只落盘、界面只留一行（2026-12-29 现场反馈）。

``ps3cli /pswN show termlog`` 与 ``ps3cli /cN show termlog type=config`` 是**配置变更
日志**：备份阶段的旁证材料，一次几百到上千行。它整段回放进 GUI 日志页会把
"刷到哪一步、为什么失败"那一屏冲掉。口径：

* 落盘（``host.log`` / ``<stage>.log``）**一字不少** —— 审计与排障要看原文；
* 界面观察点（``remote_recorder``）拿到的记录，``output`` 换成一行去向说明；
* 其它命令（``show all`` / ``show pcieswinfo`` 等）**照旧整段回放**，不得顺手缩减。
"""

from __future__ import annotations

from datetime import datetime, timezone

from firmware_manager.config import load_settings
from firmware_manager.constants import DeviceType, JobStatus, TaskStage
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.remote_event import RemoteRecord, RemoteRecordKind
from firmware_manager.paths import Layout

_JOB_ID = "JOB-20261229T115716-GERRY-PC-001"
_TERMLOG_OUTPUT = "\n".join(
    ["TermLog:"] + [f"1988/01/01/00:00:01.{i:03d} [INFO] line {i}" for i in range(1200)]
)


class _Recorder:
    """只当 ``remote_recorder`` 容器用的假状态对象（``_note_remote`` 只读这个属性）。"""

    def __init__(self) -> None:
        self.records: list[RemoteRecord] = []
        self.remote_recorder = self.records.append


def _runner(tmp_path, settings_path, recorder: _Recorder) -> tuple[TaskRunner, Layout]:
    layout = Layout(root=tmp_path)
    job = UpgradeJob(
        job_id=_JOB_ID,
        name="termlog-quiet",
        created_by="tester",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=("srv-010",),
        status=JobStatus.RUNNING,
    )
    host = Host(id="srv-010", hostname="机柜A-01", address="172.17.235.251", username="root")
    device = Device(
        device_id="d-0000_2f_00_0",
        host_id="srv-010",
        device_type=DeviceType.SWITCH,
        vendor="stars",
        model="c82psw63104",
        pci_address="0000:2f:00.0",
    )
    runner = TaskRunner(
        job=job,
        host=host,
        device=device,
        settings=load_settings(settings_path),
        state=recorder,  # type: ignore[arg-type]
        layout=layout,
    )
    runner._stage = TaskStage.BACKUP
    return runner, layout


def _record(command: str, output: str) -> RemoteRecord:
    return RemoteRecord(
        at=datetime.now(timezone.utc).isoformat(),
        kind=RemoteRecordKind.RUN,
        command=command,
        return_code=0,
        output=output,
    )


def test_termlog_output_is_elided_on_screen_but_complete_on_disk(tmp_path, settings_path) -> None:
    recorder = _Recorder()
    runner, layout = _runner(tmp_path, settings_path, recorder)

    runner._note_remote(_record("ps3cli /psw0 show termlog", _TERMLOG_OUTPUT))

    assert len(recorder.records) == 1
    shown = recorder.records[0]
    assert shown.output is not None
    assert len(shown.output.splitlines()) == 1, "界面只该收到一行去向说明"
    assert "1201 行" in shown.output
    assert f"logs/{_JOB_ID}/srv-010/host.log" in shown.output
    assert shown.meta.get("output_elided_lines") == 1201
    # 命令本身仍要回放：现场要知道备份阶段跑过这条
    assert shown.command == "ps3cli /psw0 show termlog"

    host_log = layout.host_dir(_JOB_ID, "srv-010") / "host.log"
    device_log = layout.device_dir(_JOB_ID, "srv-010", "d-0000_2f_00_0") / "backup.log"
    for path in (host_log, device_log):
        text = path.read_text(encoding="utf-8")
        assert "line 0" in text and "line 1199" in text, f"{path} 丢了 termlog 原文"


def test_termlog_type_config_command_is_also_elided(tmp_path, settings_path) -> None:
    recorder = _Recorder()
    runner, _ = _runner(tmp_path, settings_path, recorder)

    runner._note_remote(_record("ps3cli /c0 show termlog type=config", _TERMLOG_OUTPUT))

    shown = recorder.records[0]
    assert shown.output is not None and len(shown.output.splitlines()) == 1
    assert "已完整写入" in shown.output


def test_other_commands_keep_full_output_in_the_ui(tmp_path, settings_path) -> None:
    recorder = _Recorder()
    runner, _ = _runner(tmp_path, settings_path, recorder)

    runner._note_remote(_record("ps3cli /psw0 show pcieswinfo", _TERMLOG_OUTPUT))

    shown = recorder.records[0]
    assert shown.output == _TERMLOG_OUTPUT
    assert "output_elided_lines" not in shown.meta


def test_termlog_without_output_is_left_alone(tmp_path, settings_path) -> None:
    recorder = _Recorder()
    runner, _ = _runner(tmp_path, settings_path, recorder)

    runner._note_remote(_record("ps3cli /psw0 show termlog", ""))

    shown = recorder.records[0]
    assert shown.output == ""
    assert "output_elided_lines" not in shown.meta
