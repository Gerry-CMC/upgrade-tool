"""「待人工处置」口径一致性 + 失败详情打印 —— 2026-10-03 修复的护栏。

**现场症状（修复前）**：一台越过刷写边界的失败设备（``final_state=FAILED``，
即"设备已被写操作触碰、实际固件版本未知"）——

* GUI Dashboard 卡片：把它算进「待人工处置 1 台」；
* 报告 ``summary.html`` 的「风险项（需人工处置）」：**0 项**；
* ``fwmanager report`` / ``fwmanager upgrade`` 退出码：**1**（通用失败）而非 **5**；
* GUI 表格里那一行：**不标红**。

**根因**：同一个语义有 7 份并行实现，其中 4 份漏掉 ``FAILED``
（详见 skill ``fwmanager-dev`` §7.34）。本文件把"必须逐条一致"钉死 ——
任何一处再写一份自己的集合，这里就会红。

用户口径（2026-10-03）：「当任务失败时，打印详细的失败信息」，
故同时钉住 CLI 的「失败详情」段必须给出**原因 + 下一步命令**。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import (
    CRITICAL_ERROR_CODES,
    MANUAL_INTERVENTION_FINAL_STATES,
    ErrorCode,
    FinalState,
    TaskFsmState,
)
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.report.conservation import check_conservation
from firmware_manager.core.report.reporter import Reporter
from firmware_manager.core.state.progress import (
    ProgressSnapshot,
    ProgressWriter,
    manual_items_of_tasks,
    needs_manual_intervention,
)
from firmware_manager.core.state.state_manager import StateManager
from firmware_manager.paths import Layout

_JOB_ID = "JOB-20261003T120000-GERRY-PC-001"


def _task(**overrides) -> UpgradeTask:
    """最小可用的 ``UpgradeTask``（键形态与生产一致，避免校验期假失败）。"""
    base = {
        "task_id": "TASK-001",
        "job_id": _JOB_ID,
        "host_id": "srv-003",
        "device_id": "d-0000_81_00_0",
    }
    base.update(overrides)
    return UpgradeTask(**base)


def _flash_failed() -> UpgradeTask:
    """越过刷写边界后失败 —— 本次修复的核心场景。"""
    return _task(
        state=TaskFsmState.FAILED,
        final_state=FinalState.FAILED,
        error_code=ErrorCode.VERIFY_VERSION_MISMATCH,
        error_message="未绑定 Manifest，无法校验版本",
        pci_address="0000:81:00.0",
    )


# ---------------------------------------------------------------------- #
# 1. 判据的数据源只有一处
# ---------------------------------------------------------------------- #
def test_manual_intervention_final_states_includes_failed() -> None:
    """``FAILED`` 必须属"待人工处置"（用户 2026-09-24 确认的口径）。

    修复前这个集合漏了 ``FAILED``，而 ``progress.py`` 另有一份含它的私有集合 ——
    同一个语义两个答案，现场表现就是"GUI 说有、报告说没有"。
    """
    assert FinalState.FAILED in MANUAL_INTERVENTION_FINAL_STATES
    assert FinalState.DEVICE_LOST in MANUAL_INTERVENTION_FINAL_STATES
    assert FinalState.HOST_UNREACHABLE in MANUAL_INTERVENTION_FINAL_STATES


def test_critical_error_codes_is_not_a_dead_constant() -> None:
    """``CRITICAL_ERROR_CODES`` 必须真的被判定函数引用（修复前全仓零引用）。"""
    from firmware_manager.core.state.progress import _MANUAL_ERROR_CODES

    assert {code.value for code in CRITICAL_ERROR_CODES} == set(_MANUAL_ERROR_CODES)


@pytest.mark.parametrize(
    ("final_state", "error_code"),
    [
        # 越过刷写边界后的失败（本次修复的主角）
        (FinalState.FAILED, ErrorCode.VERIFY_VERSION_MISMATCH),
        (FinalState.FAILED, None),
        # 回滚链路残留（历史 Job）
        (FinalState.ROLLBACK_FAILED, None),
        # 设备 / 主机层面的丢失
        (FinalState.DEVICE_LOST, ErrorCode.DEVICE_LOST),
        (FinalState.HOST_UNREACHABLE, ErrorCode.HOST_UNREACHABLE),
        # 终态"看起来正常"但必须复核
        (FinalState.SUCCESS, ErrorCode.CONFIG_DRIFT),
        # 反例：刷写前的阻断不算人工处置
        (FinalState.BLOCKED, ErrorCode.NO_SPACE),
        (FinalState.ABORTED, None),
        (FinalState.SUCCESS, None),
    ],
)
def test_critical_items_agrees_with_needs_manual_intervention(final_state, error_code) -> None:
    """**核心护栏**：报告口径（``Reporter.critical_items``）与统一判据逐条一致。

    修复前 ``critical_items`` 直接用 ``MANUAL_INTERVENTION_FINAL_STATES`` 比对
    ``final_state``，漏掉 ``FAILED`` 与"错误码命中但终态正常"两类。
    """
    task = _task(final_state=final_state, error_code=error_code)
    expected = needs_manual_intervention(final_state=final_state, error_code=error_code)
    assert bool(Reporter.critical_items([task])) is expected


def test_gui_highlight_labels_cover_failed() -> None:
    """GUI 表格的标红集合必须含 ``FAILED``（否则"说有 N 台却找不到是哪几台"）。"""
    from gui.presentation import _MANUAL_FINAL_LABELS

    assert "失败" in _MANUAL_FINAL_LABELS
    assert "设备丢失" in _MANUAL_FINAL_LABELS


def test_job_is_closed_keeps_flash_failed_job() -> None:
    """含 flash 失败设备的 Job **不得**被判为"已闭环"（否则产物会被保留策略清理）。

    这类 Job 的日志 / 报告 / 备份路径是排障证据，超期删除等于证据消失。
    """

    class _Repo:
        def __init__(self, tasks: list[UpgradeTask]) -> None:
            self._tasks = tasks

        def tasks_of_job(self, job_id: str) -> list[UpgradeTask]:
            return list(self._tasks)

    manager = StateManager(repo=_Repo([_flash_failed()]), settings=Settings())
    assert manager.job_is_closed(_JOB_ID) is False

    # 对照：全部成功时才算闭环
    ok = _task(final_state=FinalState.SUCCESS, error_code=None)
    assert StateManager(repo=_Repo([ok]), settings=Settings()).job_is_closed(_JOB_ID) is True


# ---------------------------------------------------------------------- #
# 2. 退出码：需人工介入优先于通用失败
# ---------------------------------------------------------------------- #
def test_exit_code_is_manual_intervention_for_post_flash_failure() -> None:
    """``FAILED`` 的 Job 退出码必须是 5（需人工介入），而不是 1（通用失败）。"""
    from firmware_manager.cli.upgrade import _exit_code_for
    from firmware_manager.constants import EXIT_MANUAL_INTERVENTION

    tasks = [_flash_failed()]
    code = _exit_code_for(
        FinalState.FAILED, check_conservation(tasks, expected_total=len(tasks)), tasks
    )
    assert code == EXIT_MANUAL_INTERVENTION


def test_exit_code_is_ok_when_all_success() -> None:
    from firmware_manager.cli.upgrade import _exit_code_for
    from firmware_manager.constants import EXIT_OK

    tasks = [_task(final_state=FinalState.SUCCESS, error_code=None)]
    assert (
        _exit_code_for(
            FinalState.SUCCESS, check_conservation(tasks, expected_total=len(tasks)), tasks
        )
        == EXIT_OK
    )


# ---------------------------------------------------------------------- #
# 3. CLI「失败详情」段：原因 + 下一步
# ---------------------------------------------------------------------- #
def test_failure_detail_lines_give_reason_and_next_command() -> None:
    """需人工处置的设备必须给出**失败原因**与**下一步命令**（用户口径 2026-10-03）。"""
    from firmware_manager.cli.common import failure_detail_lines

    lines = failure_detail_lines([_flash_failed()], job_id=_JOB_ID)
    text = "\n".join(lines)

    assert "需人工处置（1 项）" in text
    assert "失败原因：未绑定 Manifest，无法校验版本" in text
    assert "下一步" in text
    assert "fwmanager" in text
    # 错误码中文说明取自 Core 的 ERROR_CODES（唯一定义处）
    assert "升级后版本未达目标" in text


def test_failure_detail_lines_list_unexecuted_with_reason() -> None:
    """未成功但无需人工介入的（如预检阻断）也要给一行原因，且不进"需人工处置"。"""
    from firmware_manager.cli.common import failure_detail_lines

    blocked = _task(
        final_state=FinalState.BLOCKED,
        error_code=ErrorCode.NO_SPACE,
        error_message="预检未通过：可用空间不足",
    )
    text = "\n".join(failure_detail_lines([blocked], job_id=_JOB_ID))

    assert "需人工处置" not in text
    assert "未成功（1 项）" in text
    assert "可用空间不足" in text


def test_failure_detail_lines_silent_when_all_success() -> None:
    """全成功时不打印整段（避免每次都刷一屏"无失败"）。"""
    from firmware_manager.cli.common import failure_detail_lines

    ok = _task(final_state=FinalState.SUCCESS, error_code=None)
    assert failure_detail_lines([ok], job_id=_JOB_ID) == []


def test_error_code_description_returns_empty_for_unknown() -> None:
    """未登记错误码返回空串（不猜说法），已登记的给出 §19.3 说明。"""
    from firmware_manager.cli.common import error_code_description

    assert error_code_description("VERIFY_VERSION_MISMATCH") == "升级后版本未达目标"
    assert error_code_description("NOT_A_REAL_CODE") == ""
    assert error_code_description(None) == ""


def test_next_command_templates_point_at_real_cli_commands() -> None:
    """建议命令必须指向**真实注册过的** CLI 命令（2026-10-03 修复的护栏）。

    修复前 ``next_command_for`` 给的是 ``fwmanager verify --job … --device …``，
    而命令集里**根本没有 ``verify``** —— 现场照着敲只会得到
    ``No such command 'verify'``。所谓"一跳信息"必须是"照着敲就能跑"的，
    否则它比不给还坏（会让人以为自己敲错了）。
    """
    from firmware_manager.cli.main import cli
    from firmware_manager.core.state.progress import _NEXT_COMMAND_TEMPLATE, next_command_for

    known = set(cli.commands)
    assert known, "CLI 命令表为空，护栏会空转"

    for code, template in _NEXT_COMMAND_TEMPLATE.items():
        first = template.split()[1]  # 第 0 段是 "fwmanager"
        assert first in known, f"{code} 的建议命令指向不存在的命令：{first}"

    # 兜底命令（未登记错误码）同样必须真实存在
    fallback = next_command_for("JOB-x", "d-x", None).split()[1]
    assert fallback in known, f"兜底建议命令指向不存在的命令：{fallback}"


# ---------------------------------------------------------------------- #
# 4. 进度快照：Job 级文件真的产生，且待人工处置清单不含漏
# ---------------------------------------------------------------------- #
def test_progress_snapshot_carries_final_state() -> None:
    """``ProgressSnapshot`` 必须携带 ``final_state``（修复前根本没这个字段）。"""
    snapshot = ProgressSnapshot.of_task(_flash_failed())
    assert snapshot.final_state is FinalState.FAILED
    assert snapshot.to_payload()["final_state"] == "FAILED"


def test_progress_snapshot_carries_versions(tmp_path: Path) -> None:
    """快照必须携带版本三字段，否则 Job 收口后『任务执行』页版本列恒为"—"。

    现场根因：页面在收口后由 ``progress.json`` 回灌覆盖，而旧快照不带版本，
    于是带版本的信号行被无版本的快照行盖掉。``current_version`` 在验证后
    由执行器回写为"更新后实测"，``original_version`` 保留为"更新前基准"。
    """
    task = _task(
        final_state=FinalState.SUCCESS,
        error_code=None,
        original_version="2.10.0.6",
        target_version="2.10.0.7",
        current_version="2.10.0.7",  # 验证回写后的"更新后实测"
    )
    snapshot = ProgressSnapshot.of_task(task)
    payload = snapshot.to_payload()
    assert payload["original_version"] == "2.10.0.6"
    assert payload["target_version"] == "2.10.0.7"
    assert payload["current_version"] == "2.10.0.7"

    # 端到端：经 ``write_job`` 落盘的 Job 级快照里，设备行同样带版本
    writer = ProgressWriter(Layout(root=tmp_path))
    writer.write_job(_JOB_ID, [snapshot], [])
    devices = writer.read_job(_JOB_ID)["devices"]
    assert devices[0]["current_version"] == "2.10.0.7"
    assert devices[0]["original_version"] == "2.10.0.6"


def test_derive_manual_includes_failed() -> None:
    """从快照自动推导待人工处置清单时，``FAILED`` 必须被列出。

    修复前 ``ProgressSnapshot`` 没有 ``final_state`` 字段，
    ``getattr(snapshot, "final_state", None)`` 恒为 ``None``，
    于是只能靠 ``error_code`` 判 —— 而 ``VERIFY_VERSION_MISMATCH`` 不在复核集合里 → 恒漏。

    ⚠️ **必须经 ``of_task`` 真实构造**：手工 ``ProgressSnapshot(final_state=…)``
    会把"字段存在、但 ``of_task`` 没填充"这类洞盖住 —— 本用例初版就是这么写的，
    负向验证（``_scratch/_neg_manual_scope.py`` 的 N3）照出来它是个**假绿灯**。
    """
    snapshot = ProgressSnapshot.of_task(_flash_failed())
    # 先确认字段真的被 of_task 填上了，再看推导结果
    assert snapshot.final_state is FinalState.FAILED

    items = ProgressWriter._derive_manual(_JOB_ID, [snapshot])
    assert len(items) == 1
    # 枚举取 ``value``，不得出现 ``FinalState.FAILED`` 这种带类名的串
    assert items[0].final_state == "FAILED"
    assert items[0].error_code == "VERIFY_VERSION_MISMATCH"


def test_write_job_produces_job_level_snapshot(tmp_path: Path) -> None:
    """Job 级 ``progress.json`` 必须真的落盘，且含待人工处置清单。

    修复前 ``ProgressWriter.write_job`` 全仓无调用者 → 文件从不产生 →
    ``fwmanager job show`` 的「待人工处置」段与「快照统计」行恒为空。
    """
    layout = Layout(root=tmp_path)
    writer = ProgressWriter(layout)
    # 两台设备必须用**不同** device_id：Job 级快照按 ``(host_id, device_id)`` 去重
    tasks = [
        _flash_failed(),
        _task(
            task_id="TASK-002",
            device_id="d-0000_82_00_0",
            final_state=FinalState.SUCCESS,
        ),
    ]

    writer.write_job(_JOB_ID, [ProgressSnapshot.of_task(t) for t in tasks], [])

    payload = writer.read_job(_JOB_ID)
    assert payload["devices_total"] == 2
    assert payload["finished"] == 2
    # 走 ``_derive_manual`` 自动推导（manual 传空）—— 必须能列出 FAILED 那台
    manual = payload["manual_actions"]
    assert len(manual) == 1
    assert manual[0]["final_state"] == "FAILED"
    assert manual[0]["next_command"].startswith("fwmanager")


def test_manual_items_of_tasks_marks_flash_failed() -> None:
    """``manual_items_of_tasks``（库侧口径）与快照侧口径一致。"""
    items = manual_items_of_tasks(_JOB_ID, [_flash_failed()])
    assert len(items) == 1
    assert items[0].error_code == "VERIFY_VERSION_MISMATCH"
    assert items[0].next_command.startswith("fwmanager")


# ---------------------------------------------------------------------- #
# 5. 报告 HTML 必须给出失败原因
# ---------------------------------------------------------------------- #
def test_report_html_shows_failure_reason(tmp_path: Path) -> None:
    """报告「风险项」表必须有「失败原因」列并填入 ``error_message``。

    报告是现场唯一会打开的产物；只给错误码时仍要回查 SQLite 才知道"为什么失败"。
    """
    from firmware_manager.core.models.job import UpgradeJob

    job = UpgradeJob(
        job_id=_JOB_ID,
        name="upgrade-test",
        host_ids=("srv-003",),
        status="FAILED",
        controller_host="GERRY-PC",
        created_by="tester",
        created_at=datetime.now(timezone.utc),
    )
    tasks = [_flash_failed()]
    reporter = Reporter(layout=Layout(root=tmp_path), settings=Settings())
    path = reporter.render_html(
        job=job, tasks=tasks, conservation=check_conservation(tasks, expected_total=len(tasks))
    )

    html = Path(path).read_text(encoding="utf-8")
    assert "失败原因" in html
    assert "未绑定 Manifest，无法校验版本" in html
    # 修复前 FAILED 不进「风险项」，整张表是空的
    assert "需人工处置）— 1" in html


def test_report_advice_for_version_mismatch_asks_for_reboot_first() -> None:
    """VERIFY_VERSION_MISMATCH 的处置建议必须先「重启 / 冷启动后复验」，再谈重刷。

    声明 reboot_required / power_cycle_required 的卡刷完本就不立刻生效，
    照按状态给的通用建议一上来就「核对后重刷」，会把一块其实已经刷好的卡判死
    （用户 2026-10-13 报的现场）。错误码是排障入口，所以建议要按错误码分流。
    """
    from firmware_manager.core.activation import POWER_CYCLE_COMMAND
    from firmware_manager.core.report.reporter import _advice_for

    advice = _advice_for(_flash_failed())
    assert advice.startswith("先重启主机后复验")
    assert "断电冷启动" in advice
    # 命令与刷前提示同源：现场照着报告就能敲，不必自己去查 ipmitool 语法。
    assert POWER_CYCLE_COMMAND in advice
    # 通用兜底也要保留：复验仍为旧版本才是真失败。
    assert "禁止盲目重刷" in advice


def test_report_advice_falls_back_to_state_for_other_codes() -> None:
    """没有专属建议的错误码仍按最终状态给通用建议（不能让新分流吃掉兜底）。"""
    from firmware_manager.core.report.reporter import _advice_for

    task = _flash_failed().model_copy(update={"error_code": ErrorCode.NO_SPACE})
    assert _advice_for(task).startswith("现场核对实际固件版本")
