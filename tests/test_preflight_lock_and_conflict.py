"""预检的两处**保守化**回归（2026-10-22，P1）。

1. ``_check_device_lock`` 不再按 TTL 把"陈旧锁"当可抢占放行 —— **只要锁目录在就阻断**
   （``LOCK_HELD``，硬阻断且禁 force）。执行期仍可在心跳超时后抢占，但那是执行期带 nonce
   回读核对的判断；预检在另一个进程里按同一 TTL 放行等于把"能不能拿锁"拆成两处判定，
   且预检这处没有抢占后的归属核对。旧行为下，一把残留锁会被"顺手"放行给新任务。
2. ``_check_task_conflict`` 读库失败（SQLite busy / 迁移中）不再当"无冲突"放行 ——
   读不到就拦（``TASK_CONFLICT``，同样不可 ``--force``）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from firmware_manager.config import Settings
from firmware_manager.constants import ErrorCode
from firmware_manager.core.preflight.checks import PreflightEngine
from tests.test_task_conflict_orphans import _device, _host, _task

#: ``JOB_ID_PATTERN`` 要求 ``JOB-<YYYYMMDD>T<HHMMSS>-<主控>-<序号>``（constants.py）。
_JOB = "JOB-20261022T120000-GERRY-PC-001"
_OTHER_JOB = "JOB-20261022T130000-GERRY-PC-002"


@dataclass
class _StubResult:
    stdout: str = ""
    error_code: ErrorCode | None = None
    timed_out: bool = False


@dataclass
class _StubExecutor:
    stdout: str = ""
    error_code: ErrorCode | None = None
    timed_out: bool = False
    commands: list[str] = field(default_factory=list)

    def run(self, command: str, *, timeout: int | None = None) -> _StubResult:
        self.commands.append(command)
        return _StubResult(self.stdout, self.error_code, self.timed_out)


def _lock_meta(heartbeat: datetime, *, owner: str = "srv021", job: str = "JOB-1") -> str:
    return json.dumps(
        {
            "controller_host": owner,
            "job_id": job,
            "task_id": "TASK-001",
            "nonce": "deadbeef",
            "acquired_at": heartbeat.isoformat(),
            "heartbeat_at": heartbeat.isoformat(),
        }
    )


def _lock_engine(stdout: str) -> PreflightEngine:
    return PreflightEngine(settings=Settings(), executor=_StubExecutor(stdout))  # type: ignore[arg-type]


# ---------------------------------------------------------------- device lock
def test_absent_lock_directory_does_not_block() -> None:
    """锁目录不存在（探测无哨兵）→ 不阻断。"""
    engine = _lock_engine("")

    assert engine._check_device_lock(host=_host(), device=_device()) is None


def test_fresh_lock_is_reported_as_actively_held() -> None:
    """TTL 内的心跳 → 阻断，并把"活跃持有"与持有者写进信息。"""
    engine = _lock_engine("__FW_LOCK_DIR_PRESENT__\n" + _lock_meta(datetime.now(timezone.utc)))

    result = engine._check_device_lock(host=_host(), device=_device())

    assert result is not None and result.error_code is ErrorCode.LOCK_HELD
    assert "活跃持有" in result.message
    assert "srv021" in result.message and "JOB-1" in result.message
    assert "job recover" in result.message, "硬阻断必须给出可照做的恢复入口"


def test_stale_lock_no_longer_bypasses_the_preflight() -> None:
    """**回归**：心跳早已超 TTL 的残锁也必须阻断（旧实现返回 None = 放行）。"""
    settings = Settings()
    old = datetime.now(timezone.utc) - timedelta(seconds=settings.lock.ttl * 10 + 60)
    engine = _lock_engine("__FW_LOCK_DIR_PRESENT__\n" + _lock_meta(old))

    result = engine._check_device_lock(host=_host(), device=_device())

    assert result is not None and result.error_code is ErrorCode.LOCK_HELD
    assert "疑似残锁" in result.message, "必须确实是按陈旧锁判定的，而不是解析失败"


def test_lock_directory_with_unreadable_meta_still_blocks() -> None:
    """目录在、meta 读不出（刚 mkdir 还在写 meta / 崩溃残锁）→ 同样阻断。"""
    engine = _lock_engine("__FW_LOCK_DIR_PRESENT__\n")

    result = engine._check_device_lock(host=_host(), device=_device())

    assert result is not None and result.error_code is ErrorCode.LOCK_HELD
    assert "unknown" in result.message


def test_probe_asks_the_lock_directory_separately_from_the_meta_file() -> None:
    """探测必须用哨兵把"目录在不在"与"meta 读不读得出"分开问（否则两种语义混成一个）。"""
    executor = _StubExecutor("")
    engine = PreflightEngine(settings=Settings(), executor=executor)  # type: ignore[arg-type]

    engine._check_device_lock(host=_host(), device=_device())

    assert executor.commands, "必须真的问了一次远端"
    command = executor.commands[0]
    assert "__FW_LOCK_DIR_PRESENT__" in command
    assert "[ -d " in command, "目录存在性要用 -d 单独问"


# ------------------------------------------------------------- task conflict
class _BoomRepository:
    """读库永远失败的仓库桩：模拟 SQLite busy / 库被占用。"""

    def conflicting_tasks(self, device_ids, *, host_id=None, pci_address=None):
        raise RuntimeError("database is locked")


class _ConflictRepository:
    """返回一条运行态占用记录的仓库桩。"""

    def __init__(self, culprits: list) -> None:
        self._culprits = culprits

    def conflicting_tasks(self, device_ids, *, host_id=None, pci_address=None):
        return list(self._culprits)


def test_conflict_check_reads_nothing_when_no_repository_is_wired() -> None:
    """没接库 = 降级跳过（设备锁仍在下一项把关），这是**有意**的，不是 fail-open 缺陷。"""
    engine = PreflightEngine(settings=Settings())

    assert (
        engine._check_task_conflict(
            host=_host(), device=_device(), task=_task(job_id=_JOB, task_id="TASK-001")
        )
        is None
    )


def test_conflict_check_fails_closed_when_the_repository_cannot_be_read() -> None:
    """**回归**：读库失败必须按保守口径阻断（旧实现 ``return None`` = 放行）。"""
    engine = PreflightEngine(settings=Settings(), repository=_BoomRepository())  # type: ignore[arg-type]

    result = engine._check_task_conflict(
        host=_host(), device=_device(), task=_task(job_id=_JOB, task_id="TASK-001")
    )

    assert result is not None and result.error_code is ErrorCode.TASK_CONFLICT
    assert "无法核对设备冲突" in result.message
    assert "database is locked" in (result.raw or ""), "原始异常要留在 raw 里便于排障"


def test_conflict_check_blocks_when_a_running_task_holds_the_slot() -> None:
    """真冲突（运行态、非本任务）→ 阻断，且信息里点名占用的 Job/Task。"""
    culprit = _task(job_id=_OTHER_JOB, task_id="TASK-009")
    engine = PreflightEngine(settings=Settings(), repository=_ConflictRepository([culprit]))  # type: ignore[arg-type]

    result = engine._check_task_conflict(
        host=_host(), device=_device(), task=_task(job_id=_JOB, task_id="TASK-001")
    )

    assert result is not None and result.error_code is ErrorCode.TASK_CONFLICT
    assert _OTHER_JOB in result.message


def test_conflict_check_excludes_the_current_task_itself() -> None:
    """当前任务自己已按 PREFLIGHT 写库 —— 不排除就会"自己撞自己"，人人必挡。"""
    mine = _task(job_id=_JOB, task_id="TASK-001")
    engine = PreflightEngine(settings=Settings(), repository=_ConflictRepository([mine]))  # type: ignore[arg-type]

    assert engine._check_task_conflict(host=_host(), device=_device(), task=mine) is None
