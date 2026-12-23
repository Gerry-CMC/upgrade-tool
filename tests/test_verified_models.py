"""体检「已实测」判定：从执行历史**按具体型号**派生（``Repository.verified_models``）。

钉两组事：

1. ``verified_models`` 只在**真实执行**（所属 Job ``dry_run`` 为假）且 ``final_state ==
   SUCCESS`` 时，把设备上报的 ``(device_type, vendor, model)`` 记为已验证；dry-run /
   非 SUCCESS / 空型号都不算；同型号多台去重。
2. ``ProductModel.matches_model`` 把库里的 ``(device_type, vendor, model)`` 归一匹配回
   产品表 —— 精确到型号：``9500-8i`` 刷过不会"传染"给从没动过的 ``9500-16i``；且**不看
   PCI**（裸声明会吸收同芯片不同板卡），厂商也要对上（``TL3260-18i`` 不被 ``3260-18i`` 命中）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from firmware_manager.catalog import ProductModel
from firmware_manager.constants import FinalState, JobStatus, TaskFsmState
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask

pytestmark = pytest.mark.failure_scenario

# device 夹具默认 model="9440-8i"、vendor="broadcom"、device_type=raid。
_TRIPLE = ("raid", "broadcom", "9440-8i")


def _save_job(ctx, job_id: str, *, dry_run: bool) -> None:
    ctx.repo.save_job(
        UpgradeJob(
            job_id=job_id,
            name="verified-models",
            created_by="tester@GERRY-PC",
            controller_host="GERRY-PC",
            created_at=datetime.now(timezone.utc),
            host_ids=("srv001",),
            status=JobStatus.SUCCESS,
            dry_run=dry_run,
        )
    )


def _save_task(ctx, job_id: str, device_id: str, *, final_state: FinalState | None) -> None:
    ctx.repo.save_task(
        UpgradeTask(
            task_id="TASK-001",
            job_id=job_id,
            host_id="srv001",
            device_id=device_id,
            pci_address="0000:3b:00.0",
            state=TaskFsmState.SUCCESS,
            adapter="MockAdapter",
            final_state=final_state,
        )
    )


_JOB = "JOB-20261014T000000-GERRY-PC-001"


def test_real_success_records_model_triple(ctx, host, device) -> None:
    """真实执行 + SUCCESS → 该 ``(device_type, vendor, model)`` 进已验证集合。"""
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])
    _save_job(ctx, _JOB, dry_run=False)
    _save_task(ctx, _JOB, device.device_id, final_state=FinalState.SUCCESS)

    assert ctx.repo.verified_models() == {_TRIPLE}


def test_dry_run_success_does_not_count(ctx, host, device) -> None:
    """dry-run 的 SUCCESS 不算验证过：它压根没连目标机。"""
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])
    _save_job(ctx, _JOB, dry_run=True)
    _save_task(ctx, _JOB, device.device_id, final_state=FinalState.SUCCESS)

    assert ctx.repo.verified_models() == set()


def test_non_success_terminal_state_does_not_count(ctx, host, device) -> None:
    """FAILED 终态不背书 —— 只有真正刷成功过的型号才算已实测。"""
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])
    _save_job(ctx, _JOB, dry_run=False)
    _save_task(ctx, _JOB, device.device_id, final_state=FinalState.FAILED)

    assert ctx.repo.verified_models() == set()


def test_blank_model_device_is_skipped(ctx, host, device_factory) -> None:
    """型号为空的设备不产垃圾键（无法据此认定某个具体型号刷过）。"""
    d = device_factory(model=None)
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([d])
    _save_job(ctx, _JOB, dry_run=False)
    _save_task(ctx, _JOB, d.device_id, final_state=FinalState.SUCCESS)

    assert ctx.repo.verified_models() == set()


def test_multiple_devices_same_model_dedup(ctx, host, device_factory) -> None:
    """同型号多台设备去重成一个 ``(device_type, vendor, model)``（DISTINCT）。"""
    d1 = device_factory(device_id="d-0000_3b_00_0", pci_address="0000:3b:00.0")
    d2 = device_factory(device_id="d-0000_3c_00_0", pci_address="0000:3c:00.0")
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([d1, d2])
    _save_job(ctx, _JOB, dry_run=False)
    for dev in (d1, d2):
        _save_task(ctx, _JOB, dev.device_id, final_state=FinalState.SUCCESS)

    assert ctx.repo.verified_models() == {_TRIPLE}


def test_empty_db_yields_empty_set(ctx) -> None:
    """空库上返回空集，不抛异常（体检据此没有任何型号能列为已实测）。"""
    assert ctx.repo.verified_models() == set()


# ---------------------------------------------------------------------- #
# ProductModel.matches_model：把库里的 (device_type, vendor, model) 归一匹配回产品表
# ---------------------------------------------------------------------- #
def _product(model: str, vendor: str, device_type: str, tool: str) -> ProductModel:
    return ProductModel(
        model=model,
        vendor=vendor,
        device_type=device_type,
        firmware_dir=f"{device_type}/{vendor}/{model}",
        tool=tool,
    )


def test_matches_model_tolerates_hardware_prefix() -> None:
    """硬件上报的前后缀（``HBA 9500-8i``）能命中表里的 ``9500-8i``。"""
    p = _product("9500-8i", "broadcom", "hba", "storcli64")

    assert p.matches_model(device_type="hba", vendor="Broadcom", model="HBA 9500-8i")


def test_matches_model_does_not_leak_across_boards() -> None:
    """``9500-8i`` 刷过不能"传染"给从没动过的 ``9500-16i``（同 ``vendor:device`` 不同板卡）。"""
    p16 = _product("9500-16i", "broadcom", "hba", "storcli64")

    assert not p16.matches_model(device_type="hba", vendor="Broadcom", model="HBA 9500-8i")


def test_matches_model_requires_device_type_match() -> None:
    """device_type 不一致直接否（型号串再像也不算）。"""
    p = _product("9500-8i", "broadcom", "hba", "storcli64")

    assert not p.matches_model(device_type="raid", vendor="Broadcom", model="9500-8i")


def test_matches_model_requires_vendor_match() -> None:
    """厂商必须对上：``3260-18i``（Linkdata）刷过不能命中包含它的 ``TL3260-18i``（ZKTL）。"""
    p_zktl = _product("TL3260-18i 8G", "ZKTL", "raid", "ps3cli")

    assert not p_zktl.matches_model(device_type="raid", vendor="Linkdata", model="3260-18i 8G")


def test_matches_model_tolerates_serial_prefix() -> None:
    """Sugon IB 上报 ``I400GS1-1380-A`` 能命中表里的 ``400GS1-1380-A``。"""
    p = _product("400GS1-1380-A", "Sugon", "ib", "shcacli")

    assert p.matches_model(device_type="ib", vendor="sugon", model="I400GS1-1380-A")
