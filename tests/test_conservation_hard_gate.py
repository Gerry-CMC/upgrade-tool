"""守恒校验（约束 11 / §20）的**独立分母**与违规仍出报告的回归。

修复前 `check_conservation` 用**同一份** `task_list` 同时算 `sum(counts)` 与
`total=len(task_list)`，两边同源 → `sum(counts) == total` 恒成立，`ok` 永远为
`True`，`EXIT_CONSERVATION_BROKEN` 是死分支（计划 100 台只落 99 条也打印
`Sum=99 Total=99 OK`）。本文件钉住三件事：

1. 分母必须来自与 `results` 不同的来源（生产路径 = 本 Job 已落库 Task 数）；
2. 违反守恒时 `finalize_job` **仍产出报告**，退出码落到 3；
3. `missing_categories` 只反映真正缺失的类别（已停用的 `ROLLBACK_*` 不算）。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.constants import (
    EXIT_CONSERVATION_BROKEN,
    FinalState,
    JobStatus,
    ReportCategory,
    TaskFsmState,
)
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.report.conservation import check_conservation
from firmware_manager.errors import ConservationError

_JOB_ID = "JOB-20261022T120000-GERRY-PC-001"
_HOST_ID = "srv-conservation"


def _task(task_id: str, device_id: str, *, final_state: FinalState | None = FinalState.SUCCESS):
    """最小可用的 Task（键形态与生产一致，避免校验期假失败）。"""
    return UpgradeTask(
        task_id=task_id,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=device_id,
        # 未闭环的 Task 仍停在 PENDING；已闭环的走 SUCCESS 终态。
        state=TaskFsmState.SUCCESS if final_state is not None else TaskFsmState.PENDING,
        final_state=final_state,
    )


# ---------------------------------------------------------------------- #
# 1. 独立分母：少一条就必须判不守恒
# ---------------------------------------------------------------------- #
def test_check_conservation_rejects_results_shorter_than_denominator() -> None:
    """results 比独立分母少一条 → `ok is False`（修复前是恒真的 OK）。"""
    results = [_task("TASK-001", "d-0000_3b_00_0")]

    result = check_conservation(results, expected_total=2, denominator="test.denominator")

    assert result.ok is False
    assert result.verified is True
    assert (result.counted, result.total) == (1, 2)
    assert "MISMATCH" in result.check_line()


def test_check_conservation_without_denominator_is_unverified_not_ok() -> None:
    """拿不到独立分母时不得退化成恒真：显式 `UNVERIFIED` 且 `ok` 为假。"""
    results = [_task("TASK-001", "d-0000_3b_00_0")]

    result = check_conservation(results)

    assert result.ok is False
    assert result.verified is False
    assert "UNVERIFIED" in result.check_line()


def test_check_conservation_raises_when_a_task_is_not_closed() -> None:
    """有 Task 未落 `final_state` 时仍抛 `ConservationError`（§13.3 必居其一）。"""
    results = [_task("TASK-001", "d-0000_3b_00_0", final_state=None)]

    with pytest.raises(ConservationError):
        check_conservation(results, expected_total=1)


# ---------------------------------------------------------------------- #
# 2. missing_categories：已停用的 ROLLBACK_* 不算「缺失」
# ---------------------------------------------------------------------- #
def test_missing_categories_excludes_disabled_rollback_categories() -> None:
    """`missing_categories` 只反映真正缺失的有效类别，且不改变守恒判定口径。"""
    results = [_task("TASK-001", "d-0000_3b_00_0")]

    result = check_conservation(results, expected_total=1)

    assert result.ok is True  # 缺失集合不影响「守恒」判定
    assert ReportCategory.ROLLBACK_SUCCESS not in result.missing_categories
    assert ReportCategory.ROLLBACK_FAILED not in result.missing_categories
    # 未出现且仍有效的类别仍要成行（防止某类静默消失）
    assert ReportCategory.ABORTED in result.missing_categories


# ---------------------------------------------------------------------- #
# 3. finalize_job：守恒违规仍产出报告 + 退出码 3
# ---------------------------------------------------------------------- #
def _seed(ctx, *, device_count: int, unclosed: bool = False):
    """落库一个 Job 与 `device_count` 条 Task（分母的唯一真源即这批行）。"""
    from tests.conftest import make_device

    ctx.repo.upsert_host(Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"))
    devices = [
        make_device(
            host_id=_HOST_ID,
            device_id=f"d-0000_3b_00_{index}",
            pci_address=f"0000:3b:00.{index}",
        )
        for index in range(device_count)
    ]
    ctx.repo.upsert_devices(devices)
    job = UpgradeJob(
        job_id=_JOB_ID,
        name="conservation-gate",
        host_ids=(_HOST_ID,),
        status=JobStatus.RUNNING,
        controller_host="GERRY-PC",
        created_by="tester",
        created_at=datetime.now(timezone.utc),
    )
    ctx.repo.save_job(job)
    tasks = []
    for index, device in enumerate(devices, start=1):
        task = _task(
            f"TASK-{index:03d}",
            device.device_id,
            final_state=None if unclosed else FinalState.SUCCESS,
        )
        ctx.repo.save_task(task)
        tasks.append(task)
    return job, tasks


def test_finalize_job_renders_report_and_flags_exit_3_on_conservation_break(ctx) -> None:
    """results 比已落库 Task 少一条：`ok` 为假、报告照出、退出码落到 3。

    修复前 `check_conservation(results)` 把分母取成 `len(results)`，`ok` 恒真，
    这里永远拿不到 `EXIT_CONSERVATION_BROKEN`。
    """
    from firmware_manager.cli.upgrade import _exit_code_for
    from firmware_manager.core.orchestrator import finalize_job

    job, tasks = _seed(ctx, device_count=2)

    outcome = finalize_job(ctx, job=job, results=tasks[:1], render_reports=True)

    assert outcome.conservation.verified is True
    assert outcome.conservation.ok is False
    assert (outcome.conservation.counted, outcome.conservation.total) == (1, 2)
    assert outcome.reports, "守恒违规时报告仍必须产出（否则现场拿不到数据）"
    assert all(Path(path).exists() for path in outcome.reports)
    assert (
        _exit_code_for(outcome.job.status, outcome.conservation, tasks[:1])
        == EXIT_CONSERVATION_BROKEN
    )


def test_finalize_job_renders_unverified_report_when_task_not_closed(ctx) -> None:
    """有 Task 未闭环：`ConservationError` 不得逃出 `finalize_job`，报告照出且判 UNVERIFIED。"""
    from firmware_manager.core.orchestrator import finalize_job

    job, tasks = _seed(ctx, device_count=1, unclosed=True)

    outcome = finalize_job(ctx, job=job, results=tasks, render_reports=True)

    assert outcome.conservation.verified is False
    assert outcome.conservation.ok is False
    assert "UNVERIFIED" in outcome.conservation.check_line()
    assert outcome.reports and all(Path(path).exists() for path in outcome.reports)


# ---------------------------------------------------------------------- #
# 4. report 命令：同一调用点的退出码必须落到 3
# ---------------------------------------------------------------------- #
def test_report_command_exits_3_and_writes_artifacts_on_conservation_break(tmp_path) -> None:
    """`fwmanager report` 在不守恒时仍产出产物，但退出码必须是 3（不是 0/1/5）。"""
    from click.testing import CliRunner

    from firmware_manager.cli.context import build_context
    from firmware_manager.cli.main import cli

    settings = tmp_path / "settings.yaml"
    settings.write_text("execution:\n  max_hosts: 2\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    ctx = build_context(settings, workspace=workspace)
    ctx.repo.ensure_schema()
    _seed(ctx, device_count=1, unclosed=True)

    result = CliRunner().invoke(
        cli,
        ["report", "--job", _JOB_ID, "--workspace", str(workspace), "--settings", str(settings)],
    )

    assert result.exit_code == EXIT_CONSERVATION_BROKEN, result.output
    produced = list((workspace / "reports" / _JOB_ID).glob("*"))
    assert produced, "校验无法完成也必须产出报告（不能因为产生不了结论就不给数据）"
