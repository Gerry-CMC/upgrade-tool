"""``LogManager`` —— 分层日志（PRD §19.1）。

.. code-block:: text

    logs/<job_id>/job.log
    logs/<job_id>/summary.json
    logs/<job_id>/plan.yaml                       # 计划文件副本（审计凭证）
    logs/<job_id>/<host_id>/host.log
    logs/<job_id>/<host_id>/<device_id>/{discovery,preflight,backup,upload,pre_flash,upgrade,rollback,verify}.log
    logs/<job_id>/<host_id>/<device_id>/progress.json

**脱敏集中化（§19.1）**：脱敏在 ``Remote Executor`` 的唯一出口 :func:`redact` 完成，
本模块只消费已脱敏文本；即便上游漏做，落地前也会再过一次（防御式，不做分散实现）。
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Final

from pydantic import Field

from ..config import Settings
from ..constants import ErrorCode, TaskStage
from ..core.models.base import FrozenSchemaModel, UtcDatetime
from ..errors import FwManagerError
from ..logstore.redact import DEFAULT_REDACT_RULES, RedactRule, redact
from ..paths import Layout

#: 尾读窗口起步大小（字节）：日志文件动辄数百 MB，顺序流式读**全文件**只为取末
#: N 行是 O(文件) 的 IO——实际回看几乎只关心结尾，窗口定位读把 IO 压到
#: O(窗口)（不够再 4× 扩一次，直到盖住全文件，行为与一条条线性读完全一致）。
_TAIL_WINDOW_BYTES: Final[int] = 512 * 1024

__all__ = ["LogManager", "LogRecord"]

#: ``TaskStage`` → 设备级日志文件名（§19.1）。缺项时按 ``<stage>.log`` 兜底。
#:
#: ⚠️ 这张表与 :data:`~firmware_manager.paths.STAGE_LOG_NAMES`（"历史 Job 回看"遍历的
#: 文件名清单）**是两份清单，必须人工保持一致** —— 原注释曾写"由 STAGE_LOG_NAMES 派生"，
#: 其实从来没有派生过。漂移的后果是**静默的**：文件照写，只是回看时没人读它。
#: 2026-09-27 复核就发现 ``presence.log`` 两边对不上（有测试钉住了这件事）。
#: ``REBOOT`` 复用 ``upgrade.log``、``STATE`` 复用 ``job.log`` 是有意的：
#: 重启是刷写的收尾，状态类消息归 Job 级流水。
_STAGE_FILE: Final[dict[TaskStage, str]] = {
    #: 建连与"执行通道就绪"。过去并进 ``STATE``（→ ``job.log``），于是那几条工具探测
    #: 在设备目录里找不到自己的文件，而 ``job.log`` 是 Job 级流水 —— 一台机器几条、
    #: 上百台就淹了。单独立文件后"这台机器建连时探了什么"一开即见。
    TaskStage.CONNECT: "connect.log",
    TaskStage.DISCOVERY: "discovery.log",
    TaskStage.PREFLIGHT: "preflight.log",
    #: 设备锁的取/放 —— 单独一个文件，``preflight.log`` / ``verify.log`` 里就不该再
    #: 出现 ``mkdir … owner.meta`` 这种"不属于那一步"的命令（见 ``TaskStage.LOCK``）。
    TaskStage.LOCK: "lock.log",
    TaskStage.BACKUP: "backup.log",
    TaskStage.UPLOAD: "upload.log",
    #: 写设备前的只读守卫（cIndex 下发前复校…）—— 单独一个文件，是为了让
    #: ``upgrade.log`` 里出现的每一条命令都**真的在刷写**（见 ``TaskStage.PRE_FLASH``）。
    TaskStage.PRE_FLASH: "pre_flash.log",
    TaskStage.UPGRADE: "upgrade.log",
    TaskStage.ROLLBACK: "rollback.log",
    #: 刷写后的只读存在性探测（``lspci -nnD`` / PCI rescan）—— 不进 ``upgrade.log``，
    #: 那里出现的每一条都该**真的在刷写**（与 ``PRE_FLASH`` 同一取舍）。
    TaskStage.PRESENCE: "presence.log",
    TaskStage.VERIFY: "verify.log",
    TaskStage.REBOOT: "upgrade.log",
    TaskStage.STATE: "job.log",
}


class LogRecord(FrozenSchemaModel):
    """§19.1 单条日志字段（``command`` / ``stdout`` / ``stderr`` 必须已脱敏）。"""

    timestamp: UtcDatetime
    job_id: str
    task_id: str | None = None
    host_id: str | None = None
    device_id: str | None = None
    stage: TaskStage | None = None
    command: str | None = None
    return_code: int | None = None
    stdout: str | None = None
    stderr: str | None = None
    error_code: ErrorCode | None = None
    result: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


def _stage_file(stage: TaskStage) -> str:
    return _STAGE_FILE.get(stage, f"{stage.value}.log")


def tail_lines_from_end(path: Path, *, limit: int) -> list[str]:
    """读文件末 ``limit`` 行 —— **从尾部窗口定位读**，O(窗口) 而不是 O(文件)。

    与旧的"一行一行线性读 + 环形缓冲"结果逐行一致：同样是"去掉行终止符的最后
    ``limit`` 行"；文件不存在 / 读不了返回 ``[]``。唯一的新边界是**窗口起点**可能
    落在多字节 UTF-8 字符中间 —— 那半个字符由 ``errors="replace"`` 变成一个替代
    符出现在**首个**（随后即被丢弃的）残行上，不影响真正返回的行。

    为什么不留在调用方各写一份：``LogManager.tail``（GUI/CLI 共用）与
    ``gui.presentation._tail_lines``（历史 Job 回看）是同一个语义的两处消费，
    行数上限改天要变，口径必须只有一处。
    """
    file_path = Path(path)
    try:
        size = file_path.stat().st_size
    except OSError:
        return []
    window = _TAIL_WINDOW_BYTES
    while True:
        start = max(0, size - window)
        try:
            with file_path.open("rb") as handle:
                handle.seek(start)
                chunk = handle.read()
        except OSError:
            return []
        lines = chunk.decode("utf-8", errors="replace").splitlines()
        # 窗口没盖住全文件时，第一行可能是切在半路的残行 —— 丢弃它再数。
        if start > 0 and lines:
            lines = lines[1:]
        if len(lines) >= limit or window >= size:
            return lines[-limit:] if limit else []
        window *= 4  # tail 仍比 limit 短：再扩一档，直到把整个文件都盖进来。


def _block(lines: list[tuple[str, str]]) -> str:
    """定宽 ``Key : Value`` 块（§19.2 版式，键列 16 字符左对齐）。"""
    return "\n".join(f"{label:<16}: {value}" for label, value in lines)


def _rule(char: str = "=", width: int = 56) -> str:
    return char * width


class LogManager:
    def __init__(self, *, layout: Layout, settings: Settings) -> None:
        self._layout = layout
        self._settings = settings
        #: 附加脱敏规则的**编译缓存**：规则集只取决于 settings 的一个元组字段，
        #: 而 ``_redact_text`` 每条日志都会走 —— 逐条 ``re.compile`` 是纯热身浪费
        #: （每条命令残留输出都要过这里）。按"规则串元组"作键，配置改了自然换缓存。
        self._extra_rules_cache: tuple[tuple[str, ...], tuple[RedactRule, ...]] = ((), ())

    # ------------------------------------------------------------------
    # 目录与 job 级日志
    # ------------------------------------------------------------------
    def setup_job_logging(self, job_id: str) -> Path:
        """建 ``logs/<job_id>/`` 并落 ``job.log``；同时复制 plan 文件作审计凭证。"""
        directory = self._layout.job_dir(job_id)
        directory.mkdir(parents=True, exist_ok=True)
        log_path = self._layout.job_log(job_id)
        if not log_path.exists():
            # 幂等：重复调用不得清空既有日志（崩溃恢复会再次 setup）。
            log_path.touch()
        # plan 副本由 :meth:`attach_plan_copy` 在计划确定后落入；此处不预建空文件 ——
        # 一个 0 字节的 plan.yaml 会被误读为"本次执行没有计划文件"。
        return log_path

    def write_job(self, record: LogRecord) -> Path:
        """写 Job 级日志行（``logs/<job_id>/job.log``，§19.1）。

        与 :meth:`write_device` 的 STATE 阶段不同：那落到设备目录的 ``state.log``，
        本方法是 **跨设备汇总** —— 每台设备闭环的终态与原因在这里能一次看全
        （"状态已阻断但看不到原因"的现场排查入口）。
        """
        directory = self._layout.job_dir(record.job_id)
        directory.mkdir(parents=True, exist_ok=True)
        return self._append(directory / "job.log", record, "job.log")

    def attach_plan_copy(self, job_id: str, plan_path: Path) -> Path:
        """把本次执行使用的 plan 复制进 ``logs/<job_id>/plan.yaml``（§19.1）。"""
        source = Path(plan_path)
        if not source.is_file():
            msg = f"计划文件不存在，无法作为审计凭证归档：{source}"
            raise FwManagerError(msg)

        target = self._layout.job_plan_copy(job_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.resolve() == target.resolve():
            return target

        # 先落临时文件再 replace：GUI/报告可能正在读这份副本，避免读到半截内容。
        tmp = target.with_name(target.name + ".tmp")
        try:
            shutil.copyfile(source, tmp)
            tmp.replace(target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return target

    # ------------------------------------------------------------------
    # 分级写入
    # ------------------------------------------------------------------
    def write_host(self, record: LogRecord) -> Path:
        """写主机级日志（``logs/<job>/<host_id>/host.log``）。"""
        if not record.host_id:
            msg = "host 级日志缺少 host_id（目录键，禁止用 IP 兜底 —— §7）"
            raise FwManagerError(msg)
        directory = self._layout.host_dir(record.job_id, record.host_id)
        directory.mkdir(parents=True, exist_ok=True)
        return self._append(directory / "host.log", record, "host.log")

    def write_device(self, record: LogRecord, stage: TaskStage) -> Path:
        """写设备级阶段日志（路径键为 ``host_id`` / ``device_id``，非法键直接抛错）。"""
        if not record.host_id or not record.device_id:
            msg = "设备级日志必须同时提供 host_id 与 device_id（§19.1 目录层级）"
            raise FwManagerError(msg)
        directory = self._layout.device_dir(record.job_id, record.host_id, record.device_id)
        directory.mkdir(parents=True, exist_ok=True)
        filename = _stage_file(stage)
        if filename == "job.log":
            # STATE 阶段的设备级记录仍落到设备目录下，避免与 Job 级 job.log 混淆。
            filename = "state.log"
        return self._append(directory / filename, record, filename)

    def _append(self, path: Path, record: LogRecord, label: str) -> Path:
        """统一落地出口：**二次脱敏 + 单次 append**（多进程/多线程下按行写不易交错）。"""
        text = self.render_record(record)
        safe = self._redact_text(text)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(safe)
            if not safe.endswith("\n"):
                handle.write("\n")
        return path

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def tail(
        self, *, job_id: str, host_id: str, device_id: str, stage: TaskStage, lines: int = 200
    ) -> list[str]:
        """``GUI Log 页面`` / ``job show`` 消费（只读，不触发写）。"""
        if lines <= 0:
            msg = f"lines 必须为正数：{lines!r}"
            raise ValueError(msg)
        directory = self._layout.device_dir(job_id, host_id, device_id)
        filename = _stage_file(stage)
        if filename == "job.log":
            filename = "state.log"
        return tail_lines_from_end(directory / filename, limit=lines)

    # ------------------------------------------------------------------
    # 渲染
    # ------------------------------------------------------------------
    @staticmethod
    def render_record(record: LogRecord) -> str:
        """单条记录的可读文本（§19.1 字段全集，空字段不占行）。"""
        head = f"[{record.timestamp.isoformat()}]"
        if record.stage:
            head += f" {record.stage.value.upper()}"
        if record.task_id:
            head += f" {record.task_id}"
        if record.device_id:
            head += f" {record.device_id}"
        lines = [head]

        if record.command:
            lines.append(f"  command     : {record.command}")
        if record.return_code is not None:
            lines.append(f"  return_code : {record.return_code}")
        if record.stdout:
            lines.append("  stdout      :")
            lines.extend(f"    {line}" for line in record.stdout.splitlines())
        if record.stderr:
            lines.append("  stderr      :")
            lines.extend(f"    {line}" for line in record.stderr.splitlines())
        if record.error_code is not None:
            lines.append(f"  error_code  : {record.error_code.value}")
        if record.result:
            lines.append(f"  result      : {record.result}")
        if record.extra:
            lines.append(
                f"  extra       : {json.dumps(record.extra, ensure_ascii=False, sort_keys=True)}"
            )
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------------
    # 脱敏
    # ------------------------------------------------------------------
    def _redact_text(self, text: str) -> str:
        """落地前再过一次脱敏（防御式）。

        上游 ``RemoteExecutor`` 已做集中脱敏，这里是**最后一道网**：调用点漏传、
        手工拼装日志、异常栈里夹带凭据都能在此兜住。代价是一次正则扫描，
        远低于凭据入盘的代价（§19.1 CI 门禁为"零泄漏"）。

        追加规则取自 ``settings.security.extra_redact_patterns`` —— 只允许**加**规则，
        不提供关闭开关（默认规则集不可停用）。规则编译按配置键缓存（见 ``__init__``）。
        """
        patterns = tuple(self._settings.security.extra_redact_patterns)
        if not patterns:
            return redact(text)
        key, rules = self._extra_rules_cache
        if key != patterns:
            rules = tuple(
                RedactRule(name=f"config_{index}", pattern=re.compile(pattern, re.IGNORECASE))
                for index, pattern in enumerate(patterns)
            )
            self._extra_rules_cache = (patterns, rules)
        return redact(text, rules=(*DEFAULT_REDACT_RULES, *rules))
