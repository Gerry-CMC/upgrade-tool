"""``drivers/executor.py``：主机级驱动任务的执行（SSH/SFTP/命令全部打桩）。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import ErrorCode
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.host import Host
from firmware_manager.drivers import commands
from firmware_manager.drivers import executor as executor_module
from firmware_manager.drivers.executor import (
    RESULT_FAILED,
    RESULT_INSTALLED,
    RESULT_SKIPPED,
    RESULT_UP_TO_DATE,
    run_driver_job,
)
from firmware_manager.drivers.models import DriverCode
from firmware_manager.drivers.planner import (
    ACTION_INSTALL,
    ACTION_SKIP,
    ACTION_UP_TO_DATE,
    DriverPlanEntry,
)
from firmware_manager.hashing import sha256_bytes
from firmware_manager.paths import Layout
from firmware_manager.transport.executor import CommandResult


def _host(host_id: str = "srv-001") -> Host:
    return Host(
        id=host_id, hostname=host_id, address="10.0.0.11", port=22, username="root", enabled=True
    )


def _entry(
    host_id: str = "srv-001",
    *,
    action: str = ACTION_INSTALL,
    code: DriverCode | None = None,
    pkg: Path | None = None,
    sha: str | None = None,
    vendor: str = "linkdata",
    module: str = "ps3stor",
    driver_id: str = "linkdata-ps3stor",
) -> DriverPlanEntry:
    package = pkg or Path(__file__)  # 只要是个存在的文件；上传走假 SFTP
    return DriverPlanEntry(
        host_id=host_id,
        vendor=vendor,
        action=action,
        code=code,
        reason="测试",
        os_key="el8-x86_64",
        installed_version="2.0.0.90",
        target_version="2.0.0.105",
        package_path=package if action == ACTION_INSTALL else None,
        driver_id=driver_id,
        module=module,
        package_format="rpm",
        package_sha256=sha or sha256_bytes(b"x"),
    )


def _fail() -> AdapterResult:
    return AdapterResult.blocked(ErrorCode.SSH_CONNECT_FAILED, "连接失败")


def _auth_fail() -> AdapterResult:
    return AdapterResult.blocked(ErrorCode.AUTH_FAILED, "认证失败")


_CONCURRENCY: dict[str, object] = {
    "lock": threading.Lock(),
    "active": 0,
    "peak": 0,
    "connect_mode": "ok",
}


class _FakeSSH:
    """记录建连/关闭；``connect`` 结果由 ``_CONCURRENCY["connect_mode"]`` 控制。"""

    def __init__(self, host: Host, settings: Settings) -> None:
        self.host = host
        self.closed = False

    def connect(self) -> AdapterResult:
        with _CONCURRENCY["lock"]:
            _CONCURRENCY["active"] += 1
            _CONCURRENCY["peak"] = max(_CONCURRENCY["peak"], _CONCURRENCY["active"])
        time.sleep(0.05)
        mode = _CONCURRENCY["connect_mode"]
        if mode == "auth":
            return _auth_fail()
        if mode == "fail":
            return _fail()
        return AdapterResult.ok(message="ok")

    def privilege_prefix(self) -> str:
        # 与真实 ``SSHManager.privilege_prefix()`` 逐字一致：**不带**尾随空格。
        # 旧 fake 写的是 ``"sudo -n "``，把「模板与前缀之间缺空格」的真 bug 掩盖了。
        return "sudo -n"

    def close(self) -> None:
        self.closed = True
        with _CONCURRENCY["lock"]:
            _CONCURRENCY["active"] -= 1


class _FakeSFTP:
    jobs: list[tuple[str, str, str]] = []
    fail_sha: bool = False

    def __init__(self, ssh: _FakeSSH, settings: Settings) -> None:
        self.roots: list[str] = []

    def set_whitelist_root(self, root: str) -> None:
        self.roots.append(root)

    def ensure_remote_dir(self, remote_dir: str) -> AdapterResult:
        return AdapterResult.ok(message="ok")

    def upload(self, local: Path, remote_path: str, *, expected_sha256: str, **kw: object):
        _FakeSFTP.jobs.append((str(local), remote_path, expected_sha256))
        if _FakeSFTP.fail_sha:
            return AdapterResult.blocked(ErrorCode.FW_SHA256_MISMATCH, "上传校验失败")
        return AdapterResult.ok(message="ok")


class _FakeRemoteExecutor:
    """按命令前缀给结果；记录全部命令。"""

    calls: list[str] = []
    responses: dict[str, tuple[int, str]] = {}

    def __init__(self, ssh: _FakeSSH, settings: Settings) -> None:
        pass

    def run(self, command: str, *, timeout: int | None = None, record: bool = True):
        _FakeRemoteExecutor.calls.append(command)
        for prefix, (rc, out) in _FakeRemoteExecutor.responses.items():
            if prefix in command:
                return CommandResult(command=command, return_code=rc, stdout=out)
        return CommandResult(command=command, return_code=0, stdout="")


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _FakeSFTP.jobs = []
    _FakeSFTP.fail_sha = False
    _FakeRemoteExecutor.calls = []
    _FakeRemoteExecutor.responses = {}
    _CONCURRENCY.update({"active": 0, "peak": 0, "connect_mode": "ok"})
    monkeypatch.setattr(executor_module, "SSHManager", _FakeSSH)
    monkeypatch.setattr(executor_module, "SFTPManager", _FakeSFTP)
    monkeypatch.setattr(executor_module, "RemoteExecutor", _FakeRemoteExecutor)
    settings = Settings()
    layout = Layout(tmp_path / "workspace")
    return settings, layout


def _run(entries, hosts, settings, layout, job_id="DRV-20261223T040000-T-001", **kw):
    return run_driver_job(
        job_id=job_id, entries=entries, hosts=hosts, settings=settings, layout=layout, **kw
    )


def test_up_to_date_host_is_not_commanded_anything(wired) -> None:
    settings, layout = wired
    entry = _entry(action=ACTION_UP_TO_DATE)
    result = _run([entry], {"srv-001": _host()}, settings, layout)
    task = result.tasks[0]
    assert task.result == RESULT_UP_TO_DATE
    assert _FakeSFTP.jobs == [] and _FakeRemoteExecutor.calls == []


def test_blocked_entry_is_skipped_without_connect(wired) -> None:
    settings, layout = wired
    entry = _entry(action=ACTION_SKIP, code=DriverCode.SYSTEM_ON_CARD)
    result = _run([entry], {"srv-001": _host()}, settings, layout)
    task = result.tasks[0]
    assert task.result == RESULT_SKIPPED
    assert task.code is DriverCode.SYSTEM_ON_CARD
    assert _FakeSFTP.jobs == [] and _FakeRemoteExecutor.calls == []


def test_install_success_uploads_then_runs_rpm_then_verifies(wired) -> None:
    settings, layout = wired
    _FakeRemoteExecutor.responses = {
        "modinfo": (0, "2.0.0.105\n"),
        "lsmod": (1, ""),
    }
    result = _run([_entry()], {"srv-001": _host()}, settings, layout)
    task = result.tasks[0]
    assert task.result == RESULT_INSTALLED
    assert task.reboot_required is True
    assert task.loaded is False
    assert len(_FakeSFTP.jobs) == 1
    local, remote, sha = _FakeSFTP.jobs[0]
    assert remote.startswith("/tmp/fwmanager/DRV-20261223T040000-T-001/srv-001/")
    assert sha == sha256_bytes(b"x")
    install_calls = [c for c in _FakeRemoteExecutor.calls if " -Uvh " in c]
    assert len(install_calls) == 1
    assert "rpm -Uvh --force --nodeps" in install_calls[0]
    assert install_calls[0].startswith("sudo -n ")


def test_install_failure_keeps_real_reason(wired) -> None:
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"rpm -Uvh": (1, "error: package requires libfoo")}
    result = _run([_entry()], {"srv-001": _host()}, settings, layout)
    task = result.tasks[0]
    assert task.result == RESULT_FAILED
    assert task.code is DriverCode.INSTALL_FAILED
    assert "libfoo" in task.message


def test_permission_problem_maps_to_perm_denied(wired) -> None:
    settings, layout = wired
    _FakeRemoteExecutor.responses = {
        "rpm -Uvh": (1, "sudo: a password is required\n"),
    }
    result = _run([_entry()], {"srv-001": _host()}, settings, layout)
    assert result.tasks[0].code is DriverCode.PERM_DENIED


def test_chinese_sudo_failure_maps_to_perm_denied(wired) -> None:
    """中文 locale 的 sudo 用全角冒号（``sudo：需要密码``）—— 同样要判成权限问题。"""
    settings, layout = wired
    _FakeRemoteExecutor.responses = {
        "rpm -Uvh": (1, "sudo：需要密码\n"),
    }
    result = _run([_entry()], {"srv-001": _host()}, settings, layout)
    assert result.tasks[0].code is DriverCode.PERM_DENIED


def test_install_command_has_space_between_sudo_and_rpm(wired) -> None:
    """下发命令必须是 ``sudo -n rpm -Uvh …``，绝不能是 ``sudo -nrpm …``。"""
    settings, layout = wired
    _FakeRemoteExecutor.calls = []
    _FakeRemoteExecutor.responses = {}
    _run([_entry()], {"srv-001": _host()}, settings, layout)
    install_calls = [c for c in _FakeRemoteExecutor.calls if "-Uvh" in c]
    assert install_calls, _FakeRemoteExecutor.calls
    assert install_calls[0].startswith("sudo -n rpm -Uvh ")


def test_failed_install_reason_is_kept_verbatim(wired) -> None:
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"rpm -Uvh": (1, "error: 依赖不满足：libfoo.so")}
    result = _run([_entry()], {"srv-001": _host()}, settings, layout)
    assert "依赖不满足" in result.tasks[0].message


def test_verify_mismatch_fails_the_task(wired) -> None:
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.90\n")}
    result = _run([_entry()], {"srv-001": _host()}, settings, layout)
    task = result.tasks[0]
    assert task.result == RESULT_FAILED
    assert task.code is DriverCode.VERIFY_VERSION_MISMATCH
    assert "2.0.0.90" in task.message


def test_upload_failure_is_reported(wired) -> None:
    settings, layout = wired
    _FakeSFTP.fail_sha = True
    result = _run([_entry()], {"srv-001": _host()}, settings, layout)
    assert result.tasks[0].code is DriverCode.PACKAGE_SHA256_MISMATCH


def test_summary_files_are_written_and_conserved(wired, tmp_path: Path) -> None:
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}
    entries = [_entry("srv-001"), _entry("srv-002", action=ACTION_UP_TO_DATE)]
    hosts = {"srv-001": _host("srv-001"), "srv-002": _host("srv-002")}
    result = _run(entries, hosts, settings, layout)
    assert len(result.tasks) == len(entries)
    job_dir = layout.job_dir("DRV-20261223T040000-T-001")
    payload = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
    assert len(payload["tasks"]) == len(entries)
    csv_lines = (job_dir / "summary.csv").read_text(encoding="utf-8").strip().splitlines()
    assert len(csv_lines) == len(entries) + 1  # 表头 + 每主机一行
    assert (job_dir / "srv-001__linkdata_ps3stor.log").is_file()


def test_parallel_hosts_respect_max_hosts(wired) -> None:
    settings, layout = wired
    settings = settings.model_copy(
        update={"execution": settings.execution.model_copy(update={"max_hosts": 2})}
    )
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}
    entries = [_entry(f"srv-{i:03d}") for i in range(6)]
    hosts = {e.host_id: _host(e.host_id) for e in entries}
    result = _run(entries, hosts, settings, layout)
    assert len(result.tasks) == 6
    assert _CONCURRENCY["peak"] <= 2


def test_connection_failure_is_reported(wired) -> None:
    settings, layout = wired
    _CONCURRENCY["connect_mode"] = "auth"
    result = _run([_entry()], {"srv-001": _host()}, settings, layout)
    task = result.tasks[0]
    assert task.result == RESULT_FAILED
    assert task.code in (DriverCode.AUTH_FAILED, DriverCode.HOST_UNREACHABLE)


def test_commands_module_is_used_for_install_string(wired) -> None:
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}
    _run([_entry()], {"srv-001": _host()}, settings, layout)
    assert commands.INSTALL_RPM.split("{package}")[0] in _FakeRemoteExecutor.calls[-1] or any(
        "--nodeps" in c for c in _FakeRemoteExecutor.calls
    )


def test_two_drivers_on_same_host_run_serially_and_both_recorded(wired) -> None:
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}
    entries = [
        _entry(host_id="srv-001", module="ps3stor", driver_id="linkdata-ps3stor"),
        _entry(
            host_id="srv-001",
            module="mpt3sas",
            vendor="broadcom",
            driver_id="broadcom-mpt3sas",
            pkg=Path("mpt3sas-45.0.0.1.rpm"),
        ),
    ]
    job = _run(entries, {"srv-001": _host("srv-001")}, settings, layout)
    assert [t.result for t in job.tasks] == [RESULT_INSTALLED, RESULT_INSTALLED]
    assert [t.module for t in job.tasks] == ["ps3stor", "mpt3sas"]
    assert job.vendors == ("broadcom", "linkdata")
    job_dir = layout.job_dir(job.job_id)
    assert (job_dir / "srv-001__linkdata_ps3stor.log").is_file()
    assert (job_dir / "srv-001__broadcom_mpt3sas.log").is_file()
    # 同主机串行：第一个驱动的 lsmod 校验必须发生在第二个驱动的安装命令之前
    calls = _FakeRemoteExecutor.calls
    first_lsmod = next(i for i, cmd in enumerate(calls) if "lsmod" in cmd)
    installs = [i for i, cmd in enumerate(calls) if "--nodeps" in cmd]
    assert len(installs) == 2
    assert first_lsmod < installs[-1]


def test_summary_files_carry_module_and_vendors(wired, tmp_path: Path) -> None:
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}
    job = _run([_entry()], {"srv-001": _host("srv-001")}, settings, layout)
    job_dir = layout.job_dir(job.job_id)
    payload = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
    assert payload["vendors"] == ["linkdata"]
    assert payload["tasks"][0]["module"] == "ps3stor"
    lines = (job_dir / "summary.csv").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("host_id,vendor,module,")


# ---------------------------------------------------------------------------
# 「安装后重启」（CLI --reboot / GUI 勾选框）：默认不重启；开启后每主机只重启一次，
# 回环后复验运行版本（sysfs 运行版本 + modinfo 磁盘版本 + lsmod）。
# ---------------------------------------------------------------------------


class _RebootSpy:
    """``executor.reboot_host`` 的打桩：记录被哪台主机调用、返回预设结论。"""

    def __init__(self, result: tuple[bool, str]) -> None:
        self.result = result
        self.hosts: list[str] = []

    def __call__(self, host: Host, settings: Settings) -> tuple[bool, str]:
        self.hosts.append(host.id)
        return self.result


def _spy_reboot(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ok: bool = True,
    note: str = "主机已重启并回环（约 12s）",
) -> _RebootSpy:
    spy = _RebootSpy((ok, note))
    monkeypatch.setattr(executor_module, "reboot_host", spy)
    return spy


def test_reboot_option_is_off_by_default_and_no_shutdown_is_issued(wired, monkeypatch) -> None:
    settings, layout = wired
    spy = _spy_reboot(monkeypatch)
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}
    job = _run([_entry()], {"srv-001": _host()}, settings, layout)
    assert spy.hosts == []
    assert job.tasks[0].result == RESULT_INSTALLED
    assert job.tasks[0].reboot_required is True
    assert not any("shutdown" in c for c in _FakeRemoteExecutor.calls)


def test_reboot_option_reboots_once_per_host_and_reverifies_running_version(
    wired, monkeypatch
) -> None:
    settings, layout = wired
    spy = _spy_reboot(monkeypatch)
    _FakeRemoteExecutor.responses = {
        "modinfo": (0, "2.0.0.105\n"),
        "cat /sys/module/": (0, "2.0.0.105\n"),
        "lsmod": (0, "ps3stor 16384 0\n"),
    }
    entries = [
        _entry(host_id="srv-001", module="ps3stor", driver_id="linkdata-ps3stor"),
        _entry(
            host_id="srv-001",
            module="mpt3sas",
            vendor="broadcom",
            driver_id="broadcom-mpt3sas",
            pkg=Path("mpt3sas-45.0.0.1.rpm"),
        ),
    ]
    job = _run(entries, {"srv-001": _host("srv-001")}, settings, layout, reboot=True)
    assert spy.hosts == ["srv-001"]  # 同主机两个驱动只重启一次
    assert [t.result for t in job.tasks] == [RESULT_INSTALLED, RESULT_INSTALLED]
    for task in job.tasks:
        assert task.loaded is True
        assert task.reboot_required is False
        assert task.installed_version == "2.0.0.105"
        assert "已重启并生效" in task.message
    job_dir = layout.job_dir(job.job_id)
    reboot_log = (job_dir / "srv-001__reboot.log").read_text(encoding="utf-8")
    assert "重启" in reboot_log
    calls = _FakeRemoteExecutor.calls
    assert any("cat /sys/module/ps3stor/version" in c for c in calls)
    assert any("cat /sys/module/mpt3sas/version" in c for c in calls)


def test_reboot_running_version_mismatch_fails_the_task(wired, monkeypatch) -> None:
    settings, layout = wired
    _spy_reboot(monkeypatch)
    _FakeRemoteExecutor.responses = {
        "modinfo": (0, "2.0.0.105\n"),
        "cat /sys/module/": (0, "2.0.0.90\n"),  # 磁盘已是新版，内核里跑的还是旧模块
        "lsmod": (0, "ps3stor 16384 0\n"),
    }
    job = _run([_entry()], {"srv-001": _host()}, settings, layout, reboot=True)
    task = job.tasks[0]
    assert task.result == RESULT_FAILED
    assert task.code is DriverCode.VERIFY_VERSION_MISMATCH
    assert "重启后运行版本与目标不符" in task.message
    assert "2.0.0.90" in task.message and "2.0.0.105" in task.message


def test_reboot_module_not_loaded_after_reboot_fails_the_task(wired, monkeypatch) -> None:
    settings, layout = wired
    _spy_reboot(monkeypatch)
    _FakeRemoteExecutor.responses = {
        "modinfo": (0, "2.0.0.105\n"),
        "cat /sys/module/": (0, ""),
        "lsmod": (1, ""),
    }
    job = _run([_entry()], {"srv-001": _host()}, settings, layout, reboot=True)
    task = job.tasks[0]
    assert task.result == RESULT_FAILED
    assert task.code is DriverCode.VERIFY_VERSION_MISMATCH
    assert "未加载" in task.message


def test_reboot_not_back_marks_installed_task_reboot_timeout(wired, monkeypatch) -> None:
    settings, layout = wired
    _spy_reboot(
        monkeypatch, ok=False, note="主机已离线，但等待 900s 未回环（最后探测状态：ALL_DOWN）"
    )
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}
    job = _run([_entry()], {"srv-001": _host()}, settings, layout, reboot=True)
    task = job.tasks[0]
    assert task.result == RESULT_FAILED
    assert task.code is DriverCode.REBOOT_TIMEOUT
    assert "重启未完成" in task.message and "未回环" in task.message
    assert task.installed_version == "2.0.0.105"  # 包其实已装上，保留版本号对账


def test_reboot_is_not_attempted_when_nothing_was_installed(wired, monkeypatch) -> None:
    settings, layout = wired
    spy = _spy_reboot(monkeypatch)
    _FakeRemoteExecutor.responses = {"rpm -Uvh": (1, "error: boom")}
    job = _run([_entry()], {"srv-001": _host()}, settings, layout, reboot=True)
    assert spy.hosts == []
    assert job.tasks[0].code is DriverCode.INSTALL_FAILED


def test_reboot_is_not_attempted_when_host_is_up_to_date(wired, monkeypatch) -> None:
    settings, layout = wired
    spy = _spy_reboot(monkeypatch)
    job = _run(
        [_entry(action=ACTION_UP_TO_DATE)], {"srv-001": _host()}, settings, layout, reboot=True
    )
    assert spy.hosts == []
    assert job.tasks[0].result == RESULT_UP_TO_DATE


def test_verify_mismatch_message_carries_kernel_rejection_line(wired) -> None:
    """现场根因（kernel ABI 不符）夹在 rpm 进度条中间 —— 必须抬进失败原因。

    真实输出（``srv-004__linkdata_ps3stor.log``）里内核自检两行在中段，末行是
    ``ps3stor-2.10.0.10_el9_20241028-1  ####``，只看末行等于把根因藏起来。
    """
    settings, layout = wired
    _FakeRemoteExecutor.responses = {
        "rpm -Uvh": (
            0,
            "Verifying...                          ########################################\n"
            "准备中...                          ########################################\n"
            "正在升级/安装...\n"
            "ps3stor-2.10.0.10_el9_20241028-1      ########################################\n"
            "the kernel of the system is 5.14.0-162.6.1.el9_1.x86_64\n"
            "the rpm can only install in the kernel 5.14.0-522.el9.x86_64\n"
            "正在清理/删除...\n"
            "ps3stor-2.10.0.10_el9_20241028-1      ########################################\n",
        ),
        "modinfo": (0, "2.8.3.10\n"),
    }
    job = _run([_entry()], {"srv-001": _host()}, settings, layout)
    task = job.tasks[0]
    assert task.code is DriverCode.VERIFY_VERSION_MISMATCH
    assert "5.14.0-522.el9.x86_64" in task.message
    assert "5.14.0-162.6.1.el9_1.x86_64" in task.message  # 主机内核也一并给出
    assert "正在清理/删除" not in task.message  # 进度条不被当成根因


def test_failure_hint_falls_back_to_last_non_empty_line() -> None:
    from firmware_manager.drivers.executor import _failure_hint

    assert _failure_hint("") == ""
    assert _failure_hint("正在安装\n未知错误 X:\n\n") == "未知错误 X:"
    assert _failure_hint("正在安装\n最后一行\n") == "最后一行"


def test_progress_events_cover_stages_and_finish_done(wired, monkeypatch) -> None:
    """进度观察点：过程态（10/30/55/80/90/95）+ 终态 100 DONE，按主机×驱动成对。"""
    settings, layout = wired
    _spy_reboot(monkeypatch)
    _FakeRemoteExecutor.responses = {
        "modinfo": (0, "2.0.0.105\n"),
        "cat /sys/module/": (0, "2.0.0.105\n"),
        "lsmod": (0, "ps3stor 16384 0\n"),
    }
    events: list[dict] = []
    _run([_entry()], {"srv-001": _host()}, settings, layout, reboot=True, on_progress=events.append)
    steps = [(e["stage"], e["percent"], e["state"]) for e in events]
    assert steps == [
        ("连接 SSH", 10, "RUNNING"),
        ("上传驱动包", 30, "RUNNING"),
        ("安装（包管理器）", 55, "RUNNING"),
        ("校验模块版本", 80, "RUNNING"),
        ("重启主机", 90, "RUNNING"),
        ("重启后复验运行版本", 95, "RUNNING"),
        ("完成", 100, "DONE"),
    ]
    assert all(e["host_id"] == "srv-001" and e["vendor"] == "linkdata" for e in events)
    assert all(e["module"] == "ps3stor" for e in events)
    assert events[1]["message"] == "test_driver_executor.py"  # 上传阶段带包名


def test_progress_observer_exception_does_not_break_install(wired) -> None:
    """观察点（GUI 回调）抛异常只能吞掉 —— 安装该成功还得成功。"""
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}

    def boom(payload: dict) -> None:
        raise RuntimeError("看板炸了")

    job = _run([_entry()], {"srv-001": _host()}, settings, layout, on_progress=boom)
    assert job.tasks[0].result == RESULT_INSTALLED


def test_progress_terminal_event_is_skipped_for_up_to_date(wired) -> None:
    """已是最新 → 终态阶段的文字是「跳过」而不是「完成」（阶段列不能与状态列自相矛盾）。"""
    settings, layout = wired
    events: list[dict] = []
    _run(
        [_entry(action=ACTION_UP_TO_DATE)],
        {"srv-001": _host()},
        settings,
        layout,
        on_progress=events.append,
    )
    assert [(e["stage"], e["percent"], e["state"]) for e in events] == [("跳过", 100, "SKIPPED")]


def test_journal_observer_emits_command_lines_same_as_file(wired) -> None:
    """命令流水观察点：每写一行 journal → 一条 ``{time,host_id,stage,text}``，与落盘文件同源。"""
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}
    logs: list[dict] = []
    _run([_entry()], {"srv-001": _host()}, settings, layout, on_log=logs.append)
    assert logs
    assert all(set(entry) == {"time", "host_id", "stage", "text"} for entry in logs)
    assert all(entry["host_id"] == "srv-001" for entry in logs)
    assert all(entry["text"].strip() for entry in logs)
    stages = [entry["stage"] for entry in logs]
    assert "上传" in stages
    assert "安装" in stages
    assert "校验" in stages
    journal = (
        layout.job_dir("DRV-20261223T040000-T-001") / "srv-001__linkdata_ps3stor.log"
    ).read_text(encoding="utf-8")
    for entry in logs:
        first_line = entry["text"].splitlines()[0]
        assert f"[{entry['time']}] srv-001 {entry['stage']} {first_line}" in journal


def test_journal_observer_exception_does_not_break_install(wired) -> None:
    """命令观察点抛异常同样只能吞掉 —— 看板坏掉不能让安装失败。"""
    settings, layout = wired
    _FakeRemoteExecutor.responses = {"modinfo": (0, "2.0.0.105\n")}

    def boom(payload: dict) -> None:
        raise RuntimeError("命令面板炸了")

    job = _run([_entry()], {"srv-001": _host()}, settings, layout, on_log=boom)
    assert job.tasks[0].result == RESULT_INSTALLED


def test_reboot_skipped_is_explained_in_reboot_journal(wired, monkeypatch) -> None:
    """勾了「安装后重启」但一条都没装成：不重启，但日志必须写明为什么没重启。"""
    settings, layout = wired
    spy = _spy_reboot(monkeypatch)
    _FakeRemoteExecutor.responses = {"rpm -Uvh": (1, "error: boom")}
    job = _run([_entry()], {"srv-001": _host()}, settings, layout, reboot=True)
    assert spy.hosts == []
    journal = (layout.job_dir(job.job_id) / "srv-001__reboot.log").read_text(encoding="utf-8")
    assert "未执行重启" in journal
    assert "ps3stor=FAILED" in journal
