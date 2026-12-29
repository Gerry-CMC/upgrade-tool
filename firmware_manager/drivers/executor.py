"""主机级驱动任务的执行：上传驱动包 → 包管理器安装 → 模块版本校验。

边界（与固件执行链路刻意不共用）：

* **不是** ``core/executor/runner.py`` 的 Task：没有 FSM、没有 FLASH_BOUNDARY、没有回滚，
  也不写 SQLite（v1 只落 ``workspace/logs/<DRV-ID>/``）；
* 每主机独立一条，池大小复用 ``settings.execution.max_hosts``（与固件并发同一个旋钮）；
* 安装命令只走 :func:`~firmware_manager.drivers.commands.render_install`，
  提权前缀只取 ``SSHManager.privilege_prefix()``（固定 ``sudo -n``）；
* **不自动重启**（D9）：结果里带 ``reboot_required=True``，重启由操作员决定 ——
  只有用户**显式开启**「安装后重启」（CLI ``--reboot`` / GUI 勾选框）时，才在该主机
  全部驱动装完后重启**一次**，回环后复验运行版本（见 ``drivers/reboot.py``）。

每条远端命令都记进 ``<job_dir>/<host_id>__<vendor>_<module>.log``，行首带阶段名
（探针 / 上传 / 安装 / 校验）—— 「只读命令被阶段名盖住」是既有工程踩过的坑
（``TaskStage.PRE_FLASH`` 的由来），这里从一开始就把阶段写清。
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from ..config import Settings
from ..constants import ErrorCode
from ..core.models.host import Host
from ..identity import assert_path_safe
from ..paths import Layout
from ..transport.executor import RemoteExecutor
from ..transport.sftp import SFTPManager
from ..transport.ssh import SSHManager
from ..versioning import version_compare
from . import commands
from .models import DRIVER_CODE_LABELS, DriverCode
from .planner import ACTION_INSTALL, DriverPlanEntry
from .reboot import reboot_host
from .report import write_summary

RESULT_INSTALLED: Final[str] = "INSTALLED"
RESULT_UP_TO_DATE: Final[str] = "UP_TO_DATE"
RESULT_SKIPPED: Final[str] = "SKIPPED"
RESULT_FAILED: Final[str] = "FAILED"

#: 「进度看板」状态码（GUI 按它译成中文/着色；与 ``RESULT_*`` 分开，过程态没有 RESULT）。
PROGRESS_RUNNING: Final[str] = "RUNNING"
PROGRESS_DONE: Final[str] = "DONE"
PROGRESS_FAILED: Final[str] = "FAILED"
PROGRESS_SKIPPED: Final[str] = "SKIPPED"

#: 进度观察点：``on_progress({host_id, vendor, module, stage, state, percent, message})``。
#: 由 GUI 的 ``DriverWorker`` 传进来转发成 Qt 信号（CLI 不传 = 什么都没有，行为不变）。
ProgressCallback = Callable[[dict[str, Any]], None]

#: 命令流水观察点：``on_log({time, host_id, stage, text})`` —— 每写一行 journal 就回调一次
#: （GUI 的『命令与输出』用它；不传 = 只落文件，行为不变）。
LogCallback = Callable[[dict[str, Any]], None]


def _progress_state(result: str) -> str:
    """终态结果 ``RESULT_*`` → 看板状态码。"""
    if result == RESULT_INSTALLED:
        return PROGRESS_DONE
    if result == RESULT_FAILED:
        return PROGRESS_FAILED
    return PROGRESS_SKIPPED


def _emit_progress(
    on_progress: ProgressCallback | None,
    *,
    host_id: str,
    vendor: str,
    module: str,
    stage: str,
    percent: int,
    state: str = PROGRESS_RUNNING,
    message: str = "",
) -> None:
    """发一条进度事件；观察点抛异常一律吞掉（进度看坏掉不能让安装失败）。"""
    if on_progress is None:
        return
    try:
        on_progress(
            {
                "host_id": host_id,
                "vendor": vendor,
                "module": module,
                "stage": stage,
                "state": state,
                "percent": max(0, min(100, int(percent))),
                "message": message,
            }
        )
    except Exception:  # 观察点是旁路，绝不反向影响安装
        return


def _emit_for_tasks(
    on_progress: ProgressCallback | None,
    tasks: Sequence[DriverTaskResult],
    *,
    stage: str,
    percent: int,
    only_installed: bool = True,
) -> None:
    """给一批任务统一推进度（仅对已装成功的任务，或全部）。"""
    for task in tasks:
        if only_installed and task.result != RESULT_INSTALLED:
            continue
        _emit_progress(
            on_progress,
            host_id=task.host_id,
            vendor=task.vendor,
            module=task.module,
            stage=stage,
            percent=percent,
        )

#: 判定"权限问题"的输出特征（``sudo -n`` 缺 NOPASSWD 时退出的原文）。
#: 目标机是中文 locale 时 sudo 打的是全角冒号（``sudo：需要密码``），
#: 只写英文半角 ``sudo:`` 会判不出来 —— 两类都要。
_PERMISSION_MARKERS: Final[tuple[str, ...]] = (
    "a password is required",
    "Permission denied",
    "must be root",
    "sudo:",
    "sudo：",
    "密码",
    "sudoers",
    "no tty present",
    "a terminal is required",
)


@dataclass(frozen=True, slots=True)
class DriverTaskResult:
    """一台主机的驱动任务结果（计划条目的执行版）。"""

    host_id: str
    vendor: str
    module: str
    action: str
    result: str
    code: DriverCode | None
    installed_version: str | None
    target_version: str | None
    loaded: bool
    reboot_required: bool
    message: str


@dataclass(frozen=True, slots=True)
class DriverJobResult:
    """一次 ``driver install`` 的全部结果（逐 (主机 × 驱动) 一条，顺序与计划一致）。"""

    job_id: str
    vendors: tuple[str, ...]
    tasks: tuple[DriverTaskResult, ...]

    @property
    def installed(self) -> int:
        return sum(1 for t in self.tasks if t.result == RESULT_INSTALLED)

    @property
    def failed(self) -> int:
        return sum(1 for t in self.tasks if t.result == RESULT_FAILED)

    @property
    def skipped(self) -> int:
        return sum(1 for t in self.tasks if t.result == RESULT_SKIPPED)


class _Journal:
    """单台主机的执行日志（线程安全：每条直接 append 到该主机自己的文件）。

    ``on_log``（默认 ``None``）：GUI 看板『命令与输出』的旁路观察点，**与文件同源**
    ——每写一行就回调一次。观察点抛异常一律吞掉：看板坏掉不能让安装失败
    （与 ``on_progress`` 同一条纪律）。
    """

    def __init__(self, path: Path, host_id: str, on_log: LogCallback | None = None) -> None:
        self._path = path
        self._host_id = host_id
        self._on_log = on_log
        self._lock = threading.Lock()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text("", encoding="utf-8", newline="")

    def line(self, stage: str, text: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        with self._lock, self._path.open("a", encoding="utf-8", newline="") as handle:
            handle.write(f"[{stamp}] {self._host_id} {stage} {text}\n")
        if self._on_log is None:
            return
        try:
            self._on_log({"time": stamp, "host_id": self._host_id, "stage": stage, "text": text})
        except Exception:  # 观察点是旁路，绝不反向影响安装
            return


def _tail(text: str, *, lines: int = 20) -> str:
    rows = [row for row in (text or "").splitlines() if row.strip()]
    return "\n".join(rows[-lines:]) or "（无输出）"


def _looks_like_permission(text: str) -> bool:
    return any(marker in text for marker in _PERMISSION_MARKERS)


def _skip_result(entry: DriverPlanEntry) -> DriverTaskResult:
    result = RESULT_SKIPPED if entry.code is not None else RESULT_UP_TO_DATE
    return DriverTaskResult(
        host_id=entry.host_id,
        vendor=entry.vendor,
        module=entry.module,
        action=entry.action,
        result=result,
        code=entry.code,
        installed_version=entry.installed_version,
        target_version=entry.target_version,
        loaded=False,
        reboot_required=False,
        message=entry.reason,
    )


def _fail(
    entry: DriverPlanEntry, code: DriverCode, message: str, *, installed: str | None = None
) -> DriverTaskResult:
    return DriverTaskResult(
        host_id=entry.host_id,
        vendor=entry.vendor,
        module=entry.module,
        action=entry.action,
        result=RESULT_FAILED,
        code=code,
        installed_version=installed if installed is not None else entry.installed_version,
        target_version=entry.target_version,
        loaded=False,
        reboot_required=False,
        message=message,
    )


def _install_one(
    entry: DriverPlanEntry,
    host: Host | None,
    *,
    settings: Settings,
    layout: Layout,
    job_id: str,
    journal: _Journal,
    on_progress: ProgressCallback | None = None,
) -> DriverTaskResult:
    """单台主机的安装流程（不抛异常：所有失败都转成 ``DriverTaskResult``）。"""
    if host is None:
        return _fail(entry, DriverCode.HOST_UNREACHABLE, f"主机清单里没有 {entry.host_id}")

    def _stage(stage: str, percent: int, message: str = "") -> None:
        _emit_progress(
            on_progress,
            host_id=entry.host_id,
            vendor=entry.vendor,
            module=entry.module,
            stage=stage,
            percent=percent,
            message=message,
        )

    ssh = SSHManager(host, settings)
    try:
        journal.line("连接", f"SSH 连接 {host.address}:{host.port}")
        _stage("连接 SSH", 10)
        connected = ssh.connect()
        if not connected.is_success:
            code = (
                DriverCode.AUTH_FAILED
                if connected.error_code is ErrorCode.AUTH_FAILED
                else DriverCode.HOST_UNREACHABLE
            )
            journal.line("连接", f"失败：{connected.message}")
            return _fail(entry, code, connected.message or "SSH 连接失败")

        package = entry.package_path
        if package is None or entry.module is None or entry.package_format is None:
            return _fail(entry, DriverCode.INSTALL_FAILED, "计划条目缺少驱动包/模块信息（不允许）")

        remote_root = layout.remote_job_dir(job_id)
        remote_dir = f"{remote_root}/{assert_path_safe(entry.host_id, 'host_id')}"
        remote_pkg = f"{remote_dir}/{entry.package_path.name if package else ''}"

        sftp = SFTPManager(ssh, settings)
        sftp.set_whitelist_root(remote_root)
        prepared = sftp.ensure_remote_dir(remote_dir)
        if not prepared.is_success:
            journal.line("上传", f"建目录失败：{prepared.message}")
            return _fail(entry, DriverCode.UPLOAD_FAILED, f"远端目录创建失败：{prepared.message}")
        sftp.set_whitelist_root(remote_dir)

        journal.line("上传", f"{package.name} → {remote_pkg}")
        _stage("上传驱动包", 30, package.name)
        uploaded = sftp.upload(
            package, remote_pkg, expected_sha256=entry.package_sha256 or ""
        )
        if not uploaded.is_success:
            code = (
                DriverCode.PACKAGE_SHA256_MISMATCH
                if uploaded.error_code is ErrorCode.FW_SHA256_MISMATCH
                else DriverCode.UPLOAD_FAILED
            )
            journal.line("上传", f"失败：{uploaded.message}")
            return _fail(entry, code, f"驱动包上传失败：{uploaded.message}")

        executor = RemoteExecutor(ssh, settings)
        install_cmd = commands.render_install(
            entry.package_format, privilege=ssh.privilege_prefix(), package=remote_pkg
        )
        journal.line("安装", install_cmd)
        _stage("安装（包管理器）", 55)
        installed = executor.run(install_cmd, timeout=settings.timeout.command_timeout)
        combined = f"{installed.stdout}\n{installed.stderr}"
        journal.line("安装", f"rc={installed.return_code}\n{_tail(combined)}")
        if not installed.is_success:
            code = (
                DriverCode.PERM_DENIED
                if _looks_like_permission(combined)
                else DriverCode.INSTALL_FAILED
            )
            return _fail(entry, code, f"安装命令失败（rc={installed.return_code}）：{_tail(combined, lines=5)}")

        journal.line("校验", f"读取模块 {entry.module} 版本")
        _stage("校验模块版本", 80)
        version_result = executor.run(commands.render_module_version(entry.module))
        actual = ""
        for row in (version_result.stdout or "").splitlines():
            if row.strip():
                actual = row.strip()
                break
        journal.line("校验", f"实测版本 {actual or '（读不到）'}")
        if version_compare(actual, entry.target_version or "").order != 0:
            message = (
                f"安装后模块版本不符：实测 {actual or '（读不到）'}，"
                f"目标 {entry.target_version}"
            )
            # 根因常在安装输出的**中段**：厂商 rpm 装了却换不掉模块，会自述
            # 「the kernel of the system is 5.14.0-162.6.1.el9_1.x86_64 /
            #   the rpm can only install in the kernel 5.14.0-522.el9.x86_64」，
            # 末行却只是「ps3stor-2.10.0.10_el9_20241028-1 ###」（进度条）。
            # 所以先找内核 ABI 拒绝语句，找不到再退回末行。
            hint = _failure_hint(combined)
            if hint:
                message = f"{message}（安装输出：{hint[:240]}）"
            return _fail(
                entry,
                DriverCode.VERIFY_VERSION_MISMATCH,
                message,
                installed=actual or None,
            )

        loaded_result = executor.run(commands.render_module_loaded(entry.module))
        loaded = loaded_result.is_success
        journal.line(
            "校验",
            f"模块已加载={loaded}（未加载属预期：新驱动重启后生效）",
        )
        return DriverTaskResult(
            host_id=entry.host_id,
            vendor=entry.vendor,
            module=entry.module,
            action=entry.action,
            result=RESULT_INSTALLED,
            code=None,
            installed_version=actual,
            target_version=entry.target_version,
            loaded=loaded,
            reboot_required=True,
            message=f"安装完成（{actual}），重启后加载新模块",
        )
    except Exception as exc:
        journal.line("异常", f"{type(exc).__name__}: {exc}")
        return _fail(entry, DriverCode.INSTALL_FAILED, f"执行异常：{type(exc).__name__}: {exc}")
    finally:
        with contextlib.suppress(Exception):
            ssh.close()


def _first_line(text: str) -> str:
    for row in (text or "").splitlines():
        if row.strip():
            return row.strip()
    return ""


# 安装输出里「最可能是根因」的行的特征（小写比较）。第一条命中即可。
_FAILURE_HINT_MARKERS: Final[tuple[str, ...]] = (
    "can only install in the kernel",
    "kernel of the system is",
    "does not match the running kernel",
    "kernel module",
    "conflicts with",
    "error:",
    "failed",
)


def _failure_hint(text: str) -> str:
    """从安装输出里挑根因行：内核 ABI 拒绝语句优先，其次错误行，最后退回末行。

    厂商内核模块 rpm 的内核自检串常夹在进度条中间（见 ``_install_one`` 注释），
    只看末行会把真正原因藏起来、现场只能看到「版本不符」。
    """
    rows = [row.strip() for row in (text or "").splitlines() if row.strip()]
    if not rows:
        return ""
    lowered = [(row, row.lower()) for row in rows]
    # 内核自检常成对出现（主机内核 + 包要求内核）：两行一起给最清楚，顺序不限
    host_kernel = next((row for row, low in lowered if "kernel of the system is" in low), "")
    want_kernel = next((row for row, low in lowered if "can only install in the kernel" in low), "")
    if host_kernel and want_kernel:
        return f"{host_kernel}；{want_kernel}"
    for marker in _FAILURE_HINT_MARKERS:
        for row, low in lowered:
            if marker in low:
                return row
    return rows[-1]


def _fail_task(task: DriverTaskResult, code: DriverCode, message: str) -> DriverTaskResult:
    """把一条已装结果改判为失败（保留 installed_version / target_version，便于对账）。"""
    return replace(
        task,
        result=RESULT_FAILED,
        code=code,
        loaded=False,
        reboot_required=False,
        message=message,
    )


def _verify_after_reboot(
    task: DriverTaskResult, executor: RemoteExecutor, *, journal: _Journal
) -> DriverTaskResult:
    """重启回环后复验：运行版本（sysfs）+ 磁盘版本（modinfo）+ 是否加载，三者对齐目标才算生效。"""
    running = _first_line(executor.run(commands.render_running_module_version(task.module)).stdout)
    disk = _first_line(executor.run(commands.render_module_version(task.module)).stdout)
    loaded = executor.run(commands.render_module_loaded(task.module)).is_success
    journal.line(
        "重启校验",
        f"{task.module} 运行版本={running or '（读不到）'} 磁盘版本={disk or '（读不到）'} 已加载={loaded}",
    )
    target = task.target_version or ""
    active = running or disk
    if loaded and version_compare(active, target).order == 0:
        return replace(
            task,
            result=RESULT_INSTALLED,
            code=None,
            installed_version=active,
            loaded=True,
            reboot_required=False,
            message=f"安装完成（{active}），已重启并生效（运行版本 {active}）",
        )
    if not loaded:
        return replace(
            task,
            result=RESULT_FAILED,
            code=DriverCode.VERIFY_VERSION_MISMATCH,
            installed_version=active or None,
            loaded=False,
            reboot_required=False,
            message=(
                f"重启后模块 {task.module} 未加载：运行版本读不到"
                f"（磁盘版本 {disk or '读不到'}，目标 {target}）"
            ),
        )
    return replace(
        task,
        result=RESULT_FAILED,
        code=DriverCode.VERIFY_VERSION_MISMATCH,
        installed_version=active or None,
        loaded=True,
        reboot_required=False,
        message=f"重启后运行版本与目标不符：实测 {active}，目标 {target}",
    )


def _reboot_and_reverify(
    host: Host,
    tasks: Sequence[DriverTaskResult],
    *,
    settings: Settings,
    journal: _Journal,
    on_progress: ProgressCallback | None = None,
) -> tuple[DriverTaskResult, ...]:
    """「安装后重启」：同一主机只重启一次；回环后重连并逐条复验运行版本。

    重启失败/未回环 → 本次已装成功（``INSTALLED``）的条目改判 ``REBOOT_TIMEOUT``
    （不是安装失败：包已经装上了，只是没加载生效）。
    """
    journal.line("重启", f"已开启「安装后重启」：重启 {host.address} 让新驱动加载生效")
    _emit_for_tasks(on_progress, tasks, stage="重启主机", percent=90)
    ok, note = reboot_host(host, settings)
    journal.line("重启", note)
    if not ok:
        return tuple(
            _fail_task(t, DriverCode.REBOOT_TIMEOUT, f"安装完成（{t.installed_version}），但重启未完成：{note}")
            if t.result == RESULT_INSTALLED
            else t
            for t in tasks
        )

    ssh = SSHManager(host, settings)
    try:
        connected = ssh.connect()
        if not connected.is_success:
            message = f"安装完成且主机已重启，但复验前重连失败：{connected.message}"
            journal.line("重启校验", message)
            return tuple(
                _fail_task(t, DriverCode.REBOOT_TIMEOUT, message)
                if t.result == RESULT_INSTALLED
                else t
                for t in tasks
            )
        executor = RemoteExecutor(ssh, settings)
        _emit_for_tasks(on_progress, tasks, stage="重启后复验运行版本", percent=95)
        updated: list[DriverTaskResult] = []
        for task in tasks:
            if task.result != RESULT_INSTALLED:
                updated.append(task)
                continue
            try:
                updated.append(_verify_after_reboot(task, executor, journal=journal))
            except Exception as exc:  # 单条复验失败不拖垮整机
                journal.line("重启校验", f"{task.module} 复验异常：{type(exc).__name__}: {exc}")
                updated.append(
                    _fail_task(
                        task,
                        DriverCode.VERIFY_VERSION_MISMATCH,
                        f"重启后复验异常：{type(exc).__name__}: {exc}",
                    )
                )
        return tuple(updated)
    finally:
        with contextlib.suppress(Exception):
            ssh.close()


def _install_host(
    host_id: str,
    entries: Sequence[DriverPlanEntry],
    *,
    host: Host | None,
    settings: Settings,
    layout: Layout,
    job_id: str,
    reboot: bool = False,
    on_progress: ProgressCallback | None = None,
    on_log: LogCallback | None = None,
) -> tuple[DriverTaskResult, ...]:
    """一台主机上的多个驱动任务**串行**（同机并发跑两个 rpm/dpkg 会抢包管理器锁）。

    ``reboot=True``（用户显式开启「安装后重启」）时，本机全部驱动装完后只重启一次，
    回环后复验运行版本 —— 避免「包已装、内核里跑的还是旧模块」看起来与目标版本不符。
    没有一条装成（全失败/全跳过）时**不重启**，但在 ``<主机>__reboot.log`` 里写明「未执行重启」
    —— 否则现场勾了开关却看不到重启也没解释，会像开关没生效。
    """
    job_dir = layout.job_dir(job_id)
    tasks: list[DriverTaskResult] = []
    for entry in entries:
        log_name = f"{assert_path_safe(host_id, 'host_id')}__{entry.vendor}_{entry.module}.log"
        journal = _Journal(job_dir / log_name, host_id, on_log)
        tasks.append(
            _install_one(
                entry,
                host,
                settings=settings,
                layout=layout,
                job_id=job_id,
                journal=journal,
                on_progress=on_progress,
            )
        )
    reboot_log = f"{assert_path_safe(host_id, 'host_id')}__reboot.log"
    if reboot and host is not None and any(t.result == RESULT_INSTALLED for t in tasks):
        tasks = list(
            _reboot_and_reverify(
                host,
                tasks,
                settings=settings,
                journal=_Journal(job_dir / reboot_log, host_id, on_log),
                on_progress=on_progress,
            )
        )
    elif reboot and host is not None:
        summary = "、".join(f"{t.module}={t.result}" for t in tasks) or "无任务"
        _Journal(job_dir / reboot_log, host_id, on_log).line(
            "重启",
            f"已勾选「安装后重启」，但本机没有安装成功的驱动（{summary}），未执行重启",
        )
    return tuple(tasks)


def run_driver_job(
    *,
    job_id: str,
    entries: Sequence[DriverPlanEntry],
    hosts: Mapping[str, Host],
    settings: Settings,
    layout: Layout,
    reboot: bool = False,
    on_progress: ProgressCallback | None = None,
    on_log: LogCallback | None = None,
) -> DriverJobResult:
    """按计划条目执行：跨主机并发（``max_hosts``）、同主机多驱动串行；结果按 ``task_key`` 落盘。

    ``reboot``（默认 ``False``）：用户显式开启「安装后重启」时为 ``True`` —— 主机有驱动装成
    则重启一次并复验运行版本（见 :func:`_reboot_and_reverify`）。
    ``on_progress``（默认 ``None``）：进度看板观察点，过程态见 :func:`_emit_progress`；
    执行完还给每个条目补一条终态（``state`` = DONE / FAILED / SKIPPED，``percent`` = 100）。
    ``on_log``（默认 ``None``）：命令流水观察点 —— 每写一行 journal 就回调（见 :class:`_Journal`）。
    """
    job_dir = layout.job_dir(job_id)
    job_dir.mkdir(parents=True, exist_ok=True)

    results: dict[tuple[str, str, str], DriverTaskResult] = {}
    by_host: dict[str, list[DriverPlanEntry]] = {}
    for entry in entries:
        if entry.action == ACTION_INSTALL:
            by_host.setdefault(entry.host_id, []).append(entry)
        else:
            results[entry.task_key] = _skip_result(entry)

    workers = max(1, min(settings.execution.max_hosts, len(by_host) or 1))
    if by_host:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    _install_host,
                    host_id,
                    host_entries,
                    host=hosts.get(host_id),
                    settings=settings,
                    layout=layout,
                    job_id=job_id,
                    reboot=reboot,
                    on_progress=on_progress,
                    on_log=on_log,
                ): host_entries
                for host_id, host_entries in by_host.items()
            }
            for future in as_completed(futures):
                host_entries = futures[future]
                try:
                    for task in future.result():
                        results[(task.host_id, task.vendor, task.module)] = task
                except Exception as exc:
                    for entry in host_entries:
                        results[entry.task_key] = _fail(
                            entry,
                            DriverCode.INSTALL_FAILED,
                            f"线程异常：{type(exc).__name__}: {exc}",
                        )

    ordered = tuple(results[entry.task_key] for entry in entries)
    # 终态进度：每个条目都发一条（含 SKIPPED / UP_TO_DATE —— 看板据此把整屏收口成 100%）。
    # 阶段名按结果分三种：跳过件（已是最新 / 被阻断）写「完成」会与状态列自相矛盾。
    for task in ordered:
        if task.result == RESULT_INSTALLED:
            stage = "完成"
        elif task.result == RESULT_FAILED:
            stage = "失败"
        else:
            stage = "跳过"
        _emit_progress(
            on_progress,
            host_id=task.host_id,
            vendor=task.vendor,
            module=task.module,
            stage=stage,
            percent=100,
            state=_progress_state(task.result),
            message=task.message,
        )
    vendors = tuple(sorted({entry.vendor for entry in entries}))
    job_result = DriverJobResult(job_id=job_id, vendors=vendors, tasks=ordered)
    write_summary(job_result, layout)
    return job_result


def render_result_line(task: DriverTaskResult) -> str:
    """一行式结果文案（CLI 表格 / GUI 日志共用一份，别各写一份）。"""
    code_label = DRIVER_CODE_LABELS.get(task.code, task.code.value) if task.code else ""
    head = f"{task.host_id}  {task.vendor}/{task.module}  {task.result}"
    if code_label:
        return f"{head}  [{task.code.value if task.code else ''} {code_label}]  {task.message}"
    return f"{head}  {task.message}"


__all__ = [
    "DriverJobResult",
    "DriverTaskResult",
    "RESULT_FAILED",
    "RESULT_INSTALLED",
    "RESULT_SKIPPED",
    "RESULT_UP_TO_DATE",
    "render_result_line",
    "run_driver_job",
]
