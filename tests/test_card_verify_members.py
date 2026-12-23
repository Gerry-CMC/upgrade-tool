"""执行期"整卡版本校验"单测（``TaskRunner._verify_card_siblings``，§11.3）。

背景（2026-09-30 现场）：Linkdata 2230-18i 刷 ``/c1`` 之后整卡固件都变了，
计划已把两个控制器合并为一条 Task。合并只解决"计划被拆成两条"的问题，
**还必须确认整卡真的都刷到了目标版本** —— 否则就会出现"报告说成功、
另一个控制器还停在旧版本"的静默漏刷。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from firmware_manager.constants import DeviceType, ErrorCode, HealthStatus
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.plan import CardMember
from firmware_manager.core.models.task import UpgradeTask

pytestmark = pytest.mark.failure_scenario


def _device(device_id: str, *, version: str | None, host_id: str = "srv-003") -> Device:
    return Device(
        device_id=device_id,
        host_id=host_id,
        device_type=DeviceType.RAID,
        vendor="linkdata",
        model="2230-18i",
        pci_address="0000:81:00.1",
        controller_index_raw="c1",
        firmware_version=version,
        health=HealthStatus.OPTIMAL,
        adapter="LinkdataRAIDAdapter",
    )


def _task(*, device_id: str, members: tuple[CardMember, ...]) -> UpgradeTask:
    return UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20260930T014344-GERRY-PC-001",
        host_id="srv-003",
        device_id=device_id,
        card_members=members,
    )


@pytest.fixture
def runner(ctx, host, device, manifests):
    """真实 ``TaskRunner``（只用到 ``_discover_card_member`` 一个协作方）。"""
    from firmware_manager.core.executor.runner import TaskRunner

    job = UpgradeJob(
        job_id="JOB-20260930T014344-GERRY-PC-001",
        name="card-verify",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(host.id,),
    )
    return TaskRunner(job=job, host=host, device=device, settings=ctx.settings)


def _with_member(runner, live: Device | None, monkeypatch) -> None:
    """把成员重发现替换成固定结果（本用例只验证判定，不碰 SSH）。"""
    monkeypatch.setattr(runner, "_discover_card_member", lambda member: live)


def test_no_members_passes_without_any_probe(runner, manifests, monkeypatch) -> None:
    """单控制器卡 / 老计划：一次重发现都不该做。"""
    called: list[str] = []
    monkeypatch.setattr(
        runner, "_discover_card_member", lambda member: called.append(member.device_id)
    )
    task = _task(device_id="d-0000_81_00_0", members=())

    assert runner._verify_card_siblings(task, manifests[0]) is None
    assert called == []


def test_self_only_member_is_skipped(runner, manifests, monkeypatch) -> None:
    """成员里只有主控制器自己 → 已由 VerifyEngine 校验，这里不重复探测。"""
    called: list[str] = []
    monkeypatch.setattr(
        runner, "_discover_card_member", lambda member: called.append(member.device_id)
    )
    task = _task(
        device_id="d-0000_81_00_0",
        members=(CardMember(device_id="d-0000_81_00_0", controller_alias="c0"),),
    )

    assert runner._verify_card_siblings(task, manifests[0]) is None
    assert called == []


def test_sibling_at_target_version_passes(runner, manifests, monkeypatch) -> None:
    """兄弟控制器已达目标版本 → 整卡校验通过。"""
    target = manifests[0].target_version
    _with_member(runner, _device("d-0000_81_00_1", version=target), monkeypatch)
    task = _task(
        device_id="d-0000_81_00_0",
        members=(
            CardMember(device_id="d-0000_81_00_0", controller_alias="c0"),
            CardMember(device_id="d-0000_81_00_1", controller_alias="c1"),
        ),
    )

    assert runner._verify_card_siblings(task, manifests[0]) is None


def test_sibling_below_target_fails(runner, manifests, monkeypatch) -> None:
    """兄弟没跟上 → 判失败，并说清"须人工核对整卡版本"（绝不静默漏刷）。"""
    _with_member(runner, _device("d-0000_81_00_1", version="1.0.0.0"), monkeypatch)
    task = _task(
        device_id="d-0000_81_00_0",
        members=(
            CardMember(device_id="d-0000_81_00_0", controller_alias="c0"),
            CardMember(device_id="d-0000_81_00_1", controller_alias="c1"),
        ),
    )

    verdict = runner._verify_card_siblings(task, manifests[0])
    assert verdict is not None
    assert verdict.error_code is ErrorCode.VERIFY_VERSION_MISMATCH
    assert "c1" in verdict.message
    assert "未达目标版本" in verdict.message


def test_sibling_not_visible_fails(runner, manifests, monkeypatch) -> None:
    """兄弟升级后不可见 → fail-closed（不能因为"读不到"就当通过）。"""
    _with_member(runner, None, monkeypatch)
    task = _task(
        device_id="d-0000_81_00_0",
        members=(
            CardMember(device_id="d-0000_81_00_0", controller_alias="c0"),
            CardMember(device_id="d-0000_81_00_1", controller_alias="c1"),
        ),
    )

    verdict = runner._verify_card_siblings(task, manifests[0])
    assert verdict is not None
    assert verdict.error_code is ErrorCode.VERIFY_VERSION_MISMATCH
    assert "不可见" in verdict.message


def test_sibling_without_version_fails(runner, manifests, monkeypatch) -> None:
    """兄弟版本读不到（空串）→ fail-closed。"""
    _with_member(runner, _device("d-0000_81_00_1", version=None), monkeypatch)
    task = _task(
        device_id="d-0000_81_00_0",
        members=(
            CardMember(device_id="d-0000_81_00_0", controller_alias="c0"),
            CardMember(device_id="d-0000_81_00_1", controller_alias="c1"),
        ),
    )

    verdict = runner._verify_card_siblings(task, manifests[0])
    assert verdict is not None
    assert verdict.error_code is ErrorCode.VERIFY_VERSION_MISMATCH
    assert "读不到版本号" in verdict.message


def test_first_bad_sibling_wins(runner, manifests, monkeypatch) -> None:
    """多个兄弟时，遇到第一个不达标就返回 —— 消息指向具体那一个控制器。"""
    target = manifests[0].target_version
    live = {
        "d-0000_81_00_1": _device("d-0000_81_00_1", version=target),
        "d-0000_81_00_2": _device("d-0000_81_00_2", version="1.0.0.0"),
    }
    monkeypatch.setattr(runner, "_discover_card_member", lambda member: live[member.device_id])
    task = _task(
        device_id="d-0000_81_00_0",
        members=(
            CardMember(device_id="d-0000_81_00_0", controller_alias="c0"),
            CardMember(device_id="d-0000_81_00_1", controller_alias="c1"),
            CardMember(device_id="d-0000_81_00_2", controller_alias="c2"),
        ),
    )

    verdict = runner._verify_card_siblings(task, manifests[0])
    assert verdict is not None
    assert "c2" in verdict.message


# ======================================================================
# 成员定位：BDF 优先（计划期与执行期的 device_id 可能不同）
# ======================================================================
def test_member_matched_by_bdf_when_device_id_gained_serial_suffix() -> None:
    """计划期 ``device_id`` 与执行期不同（serial 后补读）时，仍必须按 BDF 找到成员。

    现场实测：计划里是 ``d-0000_81_00_1``，执行期发现结果是
    ``d-0000_81_00_1-P020100300000142``（``upsert_devices`` 让同一插槽沿用旧名字，
    库里名与实测派生名本来就可能不同）。按 ``device_id`` 精确匹配会误报
    "成员不可见"，把一次成功的升级判死。
    """
    from firmware_manager.core.executor.runner import _match_card_member

    live = _device("d-0000_81_00_1-P020100300000142", version="2.10.0.6")
    member = CardMember(
        device_id="d-0000_81_00_1",  # 计划期的名字：没有 serial 后缀
        pci_address="0000:81:00.1",
        controller_alias="c1",
    )

    assert _match_card_member(member, [live]) is live


def test_member_match_falls_back_to_device_id_without_bdf() -> None:
    """老计划可能没有 BDF —— 退化到 ``device_id`` 匹配；两样都对不上则返回 None。"""
    from firmware_manager.core.executor.runner import _match_card_member

    live = _device("d-x", version="2.10.0.6")
    assert _match_card_member(CardMember(device_id="d-x"), [live]) is live
    assert _match_card_member(CardMember(device_id="d-nope"), [live]) is None


def test_member_bdf_comparison_is_normalization_tolerant() -> None:
    """``0000:81:00:1``（厂商工具形态）与 ``0000:81:00.1``（lspci 形态）必须判成同一台。"""
    from firmware_manager.core.executor.runner import _match_card_member

    live = _device("d-whatever", version="2.10.0.6")  # pci_address = 0000:81:00.1
    member = CardMember(device_id="d-other", pci_address="0000:81:00:1")

    assert _match_card_member(member, [live]) is live
