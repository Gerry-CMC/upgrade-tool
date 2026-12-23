"""执行期「计划优先」—— 计划点名的 ``firmware_id`` 先于全库级联（2026-09-28 现场回归）。

现场：9560-8i 入库了 52.37.0 与 52.38 两版，两份 manifest 的 ``identity`` 彼此
相同（PCI 未声明、型号一致）。用户在第 2 步点名 52.38 生成计划，执行期
``TaskRunner._match`` 却拿实测设备去**全库**比对 —— 同时命中两版，任务在刷写前被
``AMBIGUOUS_FIRMWARE_MATCH`` 拦死（回显"命中 2 个 Manifest…禁止自动选取"）。

本文件钉住修复后的四层行为（错误码全部绑定 §19.3）：

1. **计划锁定分支**：Task / 计划条目点名了 ``firmware_id`` → 只校验"锁定的那份
   是否仍服务这台设备"，不进全库比对 —— 同型号多版本不再歧义阻断；
2. **fail-closed 出口**：锁定的包已不在仓库 / 与实测设备不符 → ``NO_MATCH`` +
   ``NO_FIRMWARE_MATCH``，**绝不改选**其它版本；
3. **§2.2 没有被削弱**：没有计划点名时，全库多命中仍然 ``BLOCKED`` +
   ``AMBIGUOUS_FIRMWARE_MATCH``；
4. 类型闸门两条路径同判据：没有可刷写 Adapter → ``UNSUPPORTED`` +
   ``UNSUPPORTED_DEVICE``（判据与文案同源于 ``Matcher.unsupported_reason``）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import ErrorCode, TaskFsmState
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.plan import UpgradePlanEntry
from firmware_manager.core.models.task import UpgradeTask

pytestmark = pytest.mark.failure_scenario

_HOST_ID = "srv001"
_DEVICE_ID = "d-0000_3b_00_0"
_JOB_ID = "JOB-20260928T090000-GERRY-PC-001"


def _manifest(
    *, identifier: str, target: str, models: tuple[str, ...] = ("9440-8i",)
) -> FirmwareManifest:
    """最小可用 Manifest（真实 Schema，走 pydantic 校验）—— identity 与现场同构：
    PCI 声明了 ``1000:10e2``、型号 ``9440-8i``，两版之间**无任何区分维度**。"""
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": identifier,
            "vendor": "broadcom",
            "device_type": "raid",
            "adapter": "MockAdapter",
            "identity": {
                "pci": [{"vendor": "1000", "device": "10e2"}],
                "models": list(models),
                "controller_modes": ["RAID"],
            },
            "target_version": target,
            "version": {"field": "FW Package", "regex": r"FW Package\s+([0-9]+\.[0-9]+)"},
            "firmware": {"file": f"firmware/{identifier}.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "storcli64", "min_tool_version": "007.1005"},
            "verify": {"expected_version": target},
            "rollback": {"supported": False, "rollback_class": "C"},
            "reboot_required": False,
            "risk_level": "medium",
        }
    )


def _two_versions() -> tuple[FirmwareManifest, FirmwareManifest]:
    """同一款卡的两个版本（现场 52.37.0 / 52.38 的等价物）。"""
    return (
        _manifest(identifier="broadcom-9440-8i-6.14", target="6.14"),
        _manifest(identifier="broadcom-9440-8i-7.20", target="7.20"),
    )


class _RepoRunner(TaskRunner):
    """``_load_manifests`` 返回给定的"仓库"——不建真仓库、不写索引、不落库。"""

    def __init__(self, *, manifests, device, entry: UpgradePlanEntry | None = None) -> None:
        super().__init__(
            job=UpgradeJob(
                job_id=_JOB_ID,
                name="plan-first",
                created_by="tester@GERRY-PC",
                controller_host="GERRY-PC",
                created_at=datetime.now(timezone.utc),
                host_ids=(_HOST_ID,),
            ),
            host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
            device=device,
            settings=Settings(),
            state=None,  # 不落库：本文件只验分流结论与绑定的 Manifest
            repo=None,
            layout=None,
            entry=entry,
        )
        self._test_manifests = tuple(manifests)

    def _load_manifests(self):
        return self._test_manifests


def _spy(runner: TaskRunner) -> list[dict]:
    """记录每次 ``_transition`` 的入参。

    ``state=None`` 时实现只做 FSM 校验、**丢弃** message / error_code ——
    §19.3 错误码要断言，只能在这里截获原始入参。
    """
    calls: list[dict] = []
    original = runner._transition

    def _wrap(task, **kwargs):
        calls.append(kwargs)
        return original(task, **kwargs)

    runner._transition = _wrap  # type: ignore[method-assign]
    return calls


def _task(*, firmware_id: str | None = None) -> UpgradeTask:
    """一个已经走到 ``MATCHING`` 的 Task（``_advance`` 支持中途起始）。"""
    extra = {"firmware_id": firmware_id} if firmware_id else {}
    return UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        state=TaskFsmState.MATCHING,
        pci_address="0000:3b:00.0",
        current_version="6.14",
        target_version="7.20",
        **extra,
    )


def _entry(*, firmware_id: str | None) -> UpgradePlanEntry | None:
    """计划条目：``_make_runner`` 交给 Runner 的那份"用户点名"。"""
    if firmware_id is None:
        return None
    return UpgradePlanEntry(
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        pci_address="0000:3b:00.0",
        current_version="6.14",
        target_version="7.20",
        firmware_id=firmware_id,
        firmware_sha256="a" * 64,
        action="UPGRADE",
    )


# ---------------------------------------------------------------------- #
# 1. 计划锁定分支：多版本并存也不再歧义阻断
# ---------------------------------------------------------------------- #
def test_plan_locked_manifest_wins_over_repo_ambiguity(device_factory) -> None:
    """Task 点名了 7.20 → 用 7.20，**不进全库比对**（旧实现这里 BLOCKED）。"""
    manifests = _two_versions()
    locked = manifests[1].id
    runner = _RepoRunner(
        manifests=manifests,
        device=device_factory(),
        entry=_entry(firmware_id=locked),
    )
    calls = _spy(runner)

    outcome = runner._match(_task(firmware_id=locked))

    assert outcome.state is TaskFsmState.PLAN_GUARD
    assert runner._manifest is not None and runner._manifest.id == locked
    assert all(call["to_state"] is not TaskFsmState.BLOCKED for call in calls), (
        "计划已点名版本，仓库里多出的旧版本不得触发 AMBIGUOUS 阻断"
    )


def test_plan_lock_falls_back_to_entry_when_task_snapshot_lacks_it(device_factory) -> None:
    """锁定来源允许退回计划条目（老计划 / Task 快照缺 ``firmware_id`` 的场景）。"""
    manifests = _two_versions()
    locked = manifests[1].id
    runner = _RepoRunner(
        manifests=manifests,
        device=device_factory(),
        entry=_entry(firmware_id=locked),
    )

    outcome = runner._match(_task(firmware_id=None))

    assert outcome.state is TaskFsmState.PLAN_GUARD
    assert runner._manifest is not None and runner._manifest.id == locked


# ---------------------------------------------------------------------- #
# 2. fail-closed：绝不改选
# ---------------------------------------------------------------------- #
def test_locked_manifest_removed_fails_closed_as_no_match(device_factory) -> None:
    """点名的 7.20 已被删出仓库 → ``NO_MATCH`` + ``NO_FIRMWARE_MATCH``（§19.3）。

    绝不退回"全库随便挑一个还能命中的"：那等于把用户点名的版本静默换成旧版。
    """
    manifests = (_two_versions()[0],)  # 只剩 6.14
    locked = "broadcom-9440-8i-7.20"
    runner = _RepoRunner(
        manifests=manifests,
        device=device_factory(),
        entry=_entry(firmware_id=locked),
    )
    calls = _spy(runner)

    outcome = runner._match(_task(firmware_id=locked))

    assert outcome.state is TaskFsmState.NO_MATCH
    assert runner._manifest is None, "没有绑定到任何 Manifest（禁止改选其它版本）"
    assert calls[-1]["error_code"] is ErrorCode.NO_FIRMWARE_MATCH
    assert locked in str(calls[-1]["message"])


def test_locked_manifest_incompatible_with_device_fails_closed(device_factory) -> None:
    """点名的包服务不了这台设备（型号冲突）→ ``NO_MATCH`` + ``NO_FIRMWARE_MATCH``。"""
    foreign = _manifest(identifier="broadcom-9999-ix-1.0", target="1.0", models=("9999-ix",))
    runner = _RepoRunner(
        manifests=(foreign,),
        device=device_factory(),
        entry=_entry(firmware_id=foreign.id),
    )
    calls = _spy(runner)

    outcome = runner._match(_task(firmware_id=foreign.id))

    assert outcome.state is TaskFsmState.NO_MATCH
    assert runner._manifest is None
    assert calls[-1]["error_code"] is ErrorCode.NO_FIRMWARE_MATCH
    assert "不符" in str(calls[-1]["message"])


# ---------------------------------------------------------------------- #
# 3. §2.2 没有被削弱：没有点名时，全库多命中仍然阻断
# ---------------------------------------------------------------------- #
def test_full_repo_match_still_blocks_on_ambiguity_without_plan_lock(
    device_factory,
) -> None:
    """无计划点名（直连路径）→ 全库级联照旧：多命中即 ``BLOCKED`` + ``AMBIGUOUS``。"""
    runner = _RepoRunner(manifests=_two_versions(), device=device_factory(), entry=None)
    calls = _spy(runner)

    outcome = runner._match(_task(firmware_id=None))

    assert outcome.state is TaskFsmState.BLOCKED
    assert calls[-1]["error_code"] is ErrorCode.AMBIGUOUS_FIRMWARE_MATCH


def test_plan_branch_keeps_the_unsupported_gate(device_factory) -> None:
    """计划锁定分支同样拦"没有可刷写 Adapter"的设备（判据与文案同 Matcher）。"""
    manifests = _two_versions()
    locked = manifests[1].id
    runner = _RepoRunner(
        manifests=manifests,
        device=device_factory(adapter=None),
        entry=_entry(firmware_id=locked),
    )
    calls = _spy(runner)

    outcome = runner._match(_task(firmware_id=locked))

    assert outcome.state is TaskFsmState.UNSUPPORTED
    assert calls[-1]["error_code"] is ErrorCode.UNSUPPORTED_DEVICE
