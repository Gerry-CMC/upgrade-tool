"""主机级重启**续跑**时必须重新绑定 Manifest（现场 JOB-20260924T090739 的根因）。

**现场症状**：srv-003 两张 Linkdata 2230-18i 刷写成功（``flash 命令成功返回``）、
主机统一重启、重连成功、设备仍在总线上 —— 然后在"升级后校验"处双双失败，
``summary.csv`` 的失败原因是 ``ROLLBACK_NO_ARTIFACT / 未绑定 Manifest，无法回滚（不尝试）``。

**真因**（``task_events`` 逐条可查）：

* ``run()`` 里 ``_match`` 明明 ``MATCH_FINISHED``（"唯一命中 Manifest linkdata-2230-18i-2.10.0.6"）；
* 但主机屏障处 ``JobOrchestrator._reboot_hosts_after_upgrade`` 用
  ``_make_runner(...)`` **新建了一个 TaskRunner**；
* 而 ``self._manifest`` 只在 ``_match`` 里赋值，``continue_after_reboot`` 又**不重跑**
  ``match``（重跑等于把 flash 再走一遍）—— 于是新 Runner 的 ``_manifest`` 恒为 ``None``；
* ``_verify`` 第一句就是 ``manifest is None`` → ``VERIFY_VERSION_MISMATCH / 未绑定 Manifest``。

即：**任何需要重启激活的 Job 都会 100% 失败在重启后的版本校验上**，与固件、
与设备都无关。``tests/test_runner_e2e.py`` 没抓到它，是因为那里
``run_host_reboot`` 与 ``continue_after_reboot`` 用的是**同一个** runner（``_manifest`` 还在），
而真实编排层用的是**新实例** —— 本文件补的就是这条缝。

修法：``TaskRunner._ensure_manifest()`` 惰性重解析（计划条目点名的 ``firmware_id``
优先，其次退回 Matcher 级联匹配），``_verify`` / ``_rollback_chain`` 都经它取 Manifest。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.constants import TaskFsmState
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.plan import UpgradePlanEntry
from firmware_manager.paths import Layout

# 复用 e2e 那份已调好的假执行通道 / Manifest / 设备夹具，避免第二份夹具漂移。
from tests.test_runner_e2e import (
    _HOST_ID,
    _JOB_ID,
    _device,
    _drive,
    _manifest,
    _StubRunner,
)

pytestmark = pytest.mark.failure_scenario


class _RebuiltRunner(_StubRunner):
    """模拟编排层在主机屏障处新建的 Runner —— ``_match`` **从未跑过**。

    ``_load_manifests()`` 按真实实现那样从"固件仓库"取（这里就是夹具那一份），
    供 :meth:`TaskRunner._ensure_manifest` 在 ``_manifest`` 为空时重解析。
    """

    def _load_manifests(self):
        return (self._manifest_for_test,)


def _entry(device_id: str, firmware_id: str) -> UpgradePlanEntry:
    """计划条目：GUI 点名的目标固件 id（``_make_runner`` 就是把它交给 Runner 的）。

    ``action=UPGRADE`` 要求同时锁定 ``firmware_id`` 与 ``firmware_sha256``（§11.3），
    故哈希照夹具 Manifest 里的值填 —— 它在本用例里只用于"条目自洽"，
    校验阶段比对的是**重读设备**的版本。
    """
    return UpgradePlanEntry(
        host_id=_HOST_ID,
        device_id=device_id,
        pci_address="0000:3b:00.0",
        current_version="6.14",
        target_version="7.20",
        firmware_id=firmware_id,
        firmware_sha256="a" * 64,
        action="UPGRADE",
    )


def _rebuilt_runner(tmp_path: Path, *, manifest) -> _RebuiltRunner:
    """装配一个**全新** Runner（等价于 ``JobOrchestrator._make_runner`` 的那一次调用）。"""
    from firmware_manager.adapters.base import AdapterContext
    from firmware_manager.config import Settings

    device = _device()
    job = UpgradeJob(
        job_id=_JOB_ID,
        name="reboot-resume",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(_HOST_ID,),
    )
    layout = Layout(root=tmp_path)
    runner = _RebuiltRunner(
        job=job,
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=device,
        settings=Settings(),
        state=None,  # 不落库：本文件只验"绑定有没有丢"与最终态
        repo=None,
        layout=layout,
        entry=_entry(device.device_id, manifest.id),
    )
    runner._manifest_for_test = manifest  # type: ignore[attr-defined]
    runner._context_for_test = AdapterContext.build(  # type: ignore[attr-defined]
        layout=layout, job_id=job.job_id, task_id="TASK-001"
    )
    return runner


def test_rebuilt_runner_starts_without_a_manifest(tmp_path: Path) -> None:
    """前置：新建的 Runner 手里**没有** Manifest —— 这正是缺陷的起点。

    没有这条前置，下面的回归用例可能因为"夹具碰巧把 ``_manifest`` 带过去了"
    而变成假绿灯。
    """
    runner = _rebuilt_runner(tmp_path, manifest=_manifest(reboot_required=True))

    assert runner._manifest is None, "新建 Runner 不该自带 Manifest（那会掩盖真因）"


def test_fresh_runner_after_host_reboot_still_verifies_the_version(tmp_path: Path) -> None:
    """**核心回归**：重启续跑走新建 Runner，也必须能完成版本校验并判成功。

    旧实现（``_verify`` 裸读 ``self._manifest``）在这里会落
    ``UPGRADE_FAILED / VERIFY_VERSION_MISMATCH / 未绑定 Manifest``，
    随后被回滚链路收成 ``FAILED / ROLLBACK_NO_ARTIFACT`` —— 与现场逐字一致。
    """
    manifest = _manifest(reboot_required=True)

    # 阶段 1：flash 成功、挂在 REBOOT_PENDING（用 run() 真跑一遍，与现场同路径）
    pending, _first = _drive(tmp_path, reboot_required=True)
    assert pending.state is TaskFsmState.REBOOT_PENDING, f"应挂在挂起点，实际 {pending.state}"

    # 阶段 2：主机屏障处新建 Runner，接着做存在性探测 → 校验
    rebuilt = _rebuilt_runner(tmp_path, manifest=manifest)
    advanced = rebuilt._transition(
        pending,
        to_state=TaskFsmState.DEVICE_PRESENCE_PROBE,
        message="本机已统一重启完成，本设备直接进入存在性探测与校验",
    )
    final = rebuilt.continue_after_reboot(advanced)

    assert final.state is TaskFsmState.SUCCESS, (
        f"重启续跑后应判成功，实际 {final.state}"
        f"（err={final.error_code.value if final.error_code else None}"
        f"｜{final.error_message or ''}）"
    )
    assert final.error_code is None, "成功不得带错误码"


def test_rebuilt_runner_resolves_the_manifest_named_by_the_plan_entry(tmp_path: Path) -> None:
    """``_ensure_manifest`` 优先用计划条目点名的 ``firmware_id``（GUI 用户点名，最精确）。

    现场那条计划里 ``firmware_id: linkdata-2230-18i-2.10.0.6``，与设备上现存的
    固件是同一份 —— 绑定丢了就该按它找回来，而不是靠"再猜一次型号"。
    """
    manifest = _manifest(reboot_required=True)
    runner = _rebuilt_runner(tmp_path, manifest=manifest)

    resolved = runner._ensure_manifest()

    assert resolved is not None
    assert resolved.id == manifest.id


def test_manifest_resolution_is_fail_closed_when_the_repo_is_empty(tmp_path: Path) -> None:
    """仓库读不到 / 无命中时**返回 ``None``**，绝不猜一个 Manifest 出来。

    ``_ensure_manifest`` 只补"绑定丢了"，不放松任何判据：真找不到就仍按
    fail-closed 落 ``UPGRADE_FAILED``（此时才是名副其实的"未绑定 Manifest"）。
    """
    runner = _rebuilt_runner(tmp_path, manifest=_manifest(reboot_required=True))
    runner._load_manifests = lambda: ()  # type: ignore[method-assign]

    assert runner._ensure_manifest() is None
