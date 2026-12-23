"""组件同升在报告三产物里的契约（T7，2026-10-16）。

报告是**对外产物**，只做加法：既有字段与 CSV 列序一字不动，逐组件明细以新字段 /
新列进入；``schema_version`` 升 2。

最重要的一条在这份文件的第一个用例里：双组件 Task 上 ``task.target_version`` 这类单值
派生视图**会抛**（那是给执行期调用方的护栏）。报告是**事后取证**的产物 —— 它在任务失败
之后才生成，绝不能在生成报告这一步再炸一次：那会让"设备已被写坏"的现场连一份记录都留不下。
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import (
    REPORT_SCHEMA_VERSION,
    Component,
    ComponentOutcome,
    ErrorCode,
    FinalState,
    TaskFsmState,
)
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import TaskComponent, UpgradeTask
from firmware_manager.core.report.conservation import check_conservation
from firmware_manager.core.report.reporter import Reporter, _advice_for
from firmware_manager.paths import Layout

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20261016T090000-GERRY-PC-001"

#: 组件化升级之前的 CSV 列序 —— 契约，动一个都算破坏消费方。
_LEGACY_CSV_FIELDS = (
    "task_id",
    "job_id",
    "host_id",
    "hostname",
    "device_id",
    "pci_address",
    "controller_alias",
    "state",
    "result",
    "rollback_result",
    "final_state",
    "report_category",
    "original_version",
    "target_version",
    "current_version",
    "rollback_path",
    "rollback_artifact",
    "backup_path",
    "error_code",
    "error_message",
    "rollback_attempt",
    "forced",
    "force_reason",
    "forced_by",
    "operator",
    "started_at",
    "finished_at",
)


def _component(
    component: Component,
    *,
    current: str,
    target: str,
    outcome: ComponentOutcome | None,
) -> TaskComponent:
    return TaskComponent(
        component=component,
        current_version=current,
        original_version=current,
        target_version=target,
        manifest_id=f"{component.value}-pkg",
        image_sha256="a" * 64,
        uploaded=True,
        flash_issued=outcome is not None,
        outcome=outcome,
        error_code=(
            ErrorCode.VERIFY_VERSION_MISMATCH if outcome is ComponentOutcome.FAILED else None
        ),
    )


def _task(**overrides) -> UpgradeTask:
    base = {
        "task_id": "TASK-001",
        "job_id": _JOB_ID,
        "host_id": "srv-003",
        "device_id": "d-0000_81_00_0",
    }
    base.update(overrides)
    return UpgradeTask(**base)


def _pair(*, cpld: ComponentOutcome | None, firmware: ComponentOutcome | None) -> UpgradeTask:
    """CPLD + 固件同升的一条 Task（两个组件各自留痕）。"""
    return _task(
        state=TaskFsmState.FAILED,
        final_state=FinalState.FAILED,
        error_code=ErrorCode.VERIFY_VERSION_MISMATCH,
        error_message="组件同升未完成",
        pci_address="0000:81:00.0",
        components=(
            _component(Component.CPLD, current="1.0.0.5", target="1.0.0.5", outcome=cpld),
            _component(Component.FIRMWARE, current="2.10.0.4", target="2.10.0.6", outcome=firmware),
        ),
    )


def _single() -> UpgradeTask:
    return _task(
        state=TaskFsmState.SUCCESS,
        final_state=FinalState.SUCCESS,
        pci_address="0000:41:00.0",
        components=(
            _component(
                Component.FIRMWARE,
                current="2.10.0.6",
                target="2.10.0.6",
                outcome=ComponentOutcome.SUCCEEDED,
            ),
        ),
    )


def _job() -> UpgradeJob:
    return UpgradeJob(
        job_id=_JOB_ID,
        name="pair-report",
        host_ids=("srv-003",),
        status="FAILED",
        controller_host="GERRY-PC",
        created_by="tester",
        created_at=datetime.now(timezone.utc),
    )


def _reporter(tmp_path: Path) -> Reporter:
    return Reporter(layout=Layout(root=tmp_path), settings=Settings())


def _render_all(tmp_path: Path, tasks: list[UpgradeTask]) -> dict[str, Path]:
    reporter = _reporter(tmp_path)
    job = _job()
    return {
        "json": reporter.render_json(
            job=job, tasks=tasks, conservation=check_conservation(tasks, expected_total=len(tasks))
        ),
        "csv": reporter.render_csv(job=job, tasks=tasks),
        "html": reporter.render_html(
            job=job, tasks=tasks, conservation=check_conservation(tasks, expected_total=len(tasks))
        ),
    }


def test_pair_renders_all_three_artifacts_without_raising(tmp_path: Path) -> None:
    """**回归钉子**：双组件 Task 必须能生成报告。

    修复前 ``render_json`` / ``render_csv`` 读 ``task.target_version``，而多组件下那条
    单值派生视图**抛 ValueError** —— 于是"设备已被写到一半"的现场连报告都拿不到。
    """
    paths = _render_all(
        tmp_path, [_pair(cpld=ComponentOutcome.SUCCEEDED, firmware=ComponentOutcome.FAILED)]
    )

    assert all(p.exists() for p in paths.values()), paths


def test_json_schema_is_two_and_carries_every_component(tmp_path: Path) -> None:
    paths = _render_all(
        tmp_path, [_pair(cpld=ComponentOutcome.SUCCEEDED, firmware=ComponentOutcome.FAILED)]
    )
    payload = json.loads(paths["json"].read_text(encoding="utf-8"))

    assert payload["schema_version"] == 2 == REPORT_SCHEMA_VERSION
    task = payload["tasks"][0]
    assert task["component_scope"] == "cpld+firmware"
    assert [item["component"] for item in task["components"]] == ["cpld", "firmware"]
    assert [item["outcome"] for item in task["components"]] == ["succeeded", "failed"]
    assert task["components"][1]["target_version"] == "2.10.0.6"
    assert task["components"][0]["flash_issued"] is True


def test_single_value_columns_are_null_for_a_pair_never_an_error(tmp_path: Path) -> None:
    """同升时单值列留空（真值在 ``components`` 里），**不是**报错、也不是猜一个。"""
    paths = _render_all(
        tmp_path, [_pair(cpld=ComponentOutcome.SUCCEEDED, firmware=ComponentOutcome.FAILED)]
    )
    payload = json.loads(paths["json"].read_text(encoding="utf-8"))
    task = payload["tasks"][0]

    assert task["target_version"] is None
    assert task["current_version"] is None
    assert task["original_version"] is None


def test_single_component_rows_are_unchanged(tmp_path: Path) -> None:
    """单组件（绝大多数现场）的单值列照旧有值 —— 既有消费方零变化。"""
    paths = _render_all(tmp_path, [_single()])
    payload = json.loads(paths["json"].read_text(encoding="utf-8"))
    task = payload["tasks"][0]

    assert task["target_version"] == "2.10.0.6"
    assert task["current_version"] == "2.10.0.6"
    assert task["component_scope"] == "firmware"
    assert task["components_half_done"] is False


def test_csv_keeps_the_old_column_order_and_appends_two(tmp_path: Path) -> None:
    """列序即契约：既有 27 列一字不动，新列**追加在末尾**。"""
    paths = _render_all(
        tmp_path, [_pair(cpld=ComponentOutcome.SUCCEEDED, firmware=ComponentOutcome.FAILED)]
    )
    with paths["csv"].open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
        handle.seek(0)
        header = next(csv.reader(handle))

    assert tuple(header[: len(_LEGACY_CSV_FIELDS)]) == _LEGACY_CSV_FIELDS
    assert tuple(header[len(_LEGACY_CSV_FIELDS) :]) == ("component_scope", "components")
    assert rows[0]["component_scope"] == "cpld+firmware"
    assert "CPLD" in rows[0]["components"]
    assert "2.10.0.6" in rows[0]["components"]


def test_half_done_pair_is_flagged_for_manual_intervention(tmp_path: Path) -> None:
    """「半新」必须写成**需人工处置**，且不得声称可自动恢复（本仓回滚已停用）。"""
    task = _pair(cpld=ComponentOutcome.SUCCEEDED, firmware=ComponentOutcome.FAILED)
    paths = _render_all(tmp_path, [task])
    payload = json.loads(paths["json"].read_text(encoding="utf-8"))

    assert payload["tasks"][0]["components_half_done"] is True

    advice = _advice_for(task)
    assert "半新" in advice
    assert "人工处置" in advice
    assert "自动回滚" in advice
    assert "冷启动" in advice, "CPLD 要掉电才生效，建议里必须写出来"
    # 报告是现场照着做的那一份：建议必须真的出现在 HTML 里。
    document = paths["html"].read_text(encoding="utf-8")
    assert "半新" in document


def test_a_fully_successful_pair_is_not_half_done(tmp_path: Path) -> None:
    task = _pair(cpld=ComponentOutcome.SUCCEEDED, firmware=ComponentOutcome.SUCCEEDED)
    paths = _render_all(tmp_path, [task])
    payload = json.loads(paths["json"].read_text(encoding="utf-8"))

    assert payload["tasks"][0]["components_half_done"] is False
    assert "半新" not in _advice_for(task)
