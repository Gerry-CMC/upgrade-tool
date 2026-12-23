"""``--force`` 链路（§17.1 / 约束 7）—— **必须在执行前生效**。

本文件钉住一条静默失效链路：``--force`` 只被 ``finalize_job``（执行**之后**）
写进 ``job.force_overrides``，而执行期的 :class:`TaskRunner` 恰恰**只从那里读**
放行码。结果是：

* 被点名的软阻断照旧拦路 —— ``--force NO_SPACE`` 等于没写；
* Task 却被标成 ``forced=True`` 并进报告 —— 读起来像"已经放行过"。

两个方向同时错，且都不报错。判据必须落在**执行前的 job.force_overrides** 上，
因为那才是执行期唯一的真相来源。

⚠️ **V1.25（2026-10-06）起本文件的样例码从 ``ARRAY_DEGRADED`` 换成 ``NO_SPACE``**：
阵列降级已按用户口径降为 ``WARNING``（"允许降级操作"，不再阻断、也就无所谓覆盖），
当前**唯一**由检查项产出的软阻断码是 ``NO_SPACE``。本文件另有一条用例专门钉住
"``ARRAY_DEGRADED`` 不再可覆盖"这件事，别把它改回去。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.constants import (
    FORCEABLE_ERROR_CODES,
    ControllerMode,
    DeviceType,
    ErrorCode,
    HealthStatus,
)
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.orchestrator import prepare_job
from firmware_manager.core.planner.planner import UpgradePlanner
from firmware_manager.core.preflight.checks import PreflightEngine

pytestmark = pytest.mark.failure_scenario

_REASON = "运维确认 /tmp 余量够用，已上报变更单 CHG-4417"
_HOST_ID = "srv-001"
#: 计划文件要求 64 位十六进制的仓库指纹（§11.2），不能随便给个短串。
_REPO_HASH = "c" * 64


def _host() -> Host:
    return Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root")


def _degraded_device() -> Device:
    """阵列 degraded 的设备（``ARRAY_DEGRADED`` 自 V1.25 起是**告警**，不再阻断）。

    ``adapter`` 必须给：没有 Adapter 的设备恒判 ``UNSUPPORTED``（只读发现，永不刷写），
    于是计划里一条 UPGRADE 都不会有、Task 数为 0，本文件的用例就落不到被测路径上。
    """
    return Device(
        device_id="d-0000_3b_00_0",
        host_id=_HOST_ID,
        device_type=DeviceType.RAID,
        vendor="broadcom",
        model="9440-8i",
        pci_address="0000:3b:00.0",
        pci_vendor_id="1000",
        pci_device_id="10e2",
        controller_mode=ControllerMode.RAID,
        firmware_version="6.14",
        health=HealthStatus.DEGRADED,
        adapter="MockAdapter",
    )


def test_forceable_codes_are_exactly_the_soft_blocks() -> None:
    """``FORCEABLE_ERROR_CODES`` 必须**恰为**软阻断码（约束 7 的静态不变量）。

    硬阻断混进来 = 一条 ``--force`` 就能越过砖卡级护栏。
    """
    from firmware_manager.constants import ERROR_CODES, BlockingLevel

    soft = {code for code, spec in ERROR_CODES.items() if spec.blocking is BlockingLevel.SOFT}
    assert soft == FORCEABLE_ERROR_CODES


# ---------------------------------------------------------------------- #
# 引擎层：放行码交给预检，软阻断必须被移出拦截集合
# ---------------------------------------------------------------------- #
class _FakeSFTP:
    """替身：远端余量恒为 1 MiB（低于 ``_MIN_FREE_BYTES = 100 MiB``）。"""

    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def remote_free_space(self, _remote_dir: str) -> int:
        return 1024 * 1024


class _FakeExecutor:
    """只为 ``_check_disk_space`` 提供 ``_ssh``；其余命令一律走 ``_safe`` 收口。"""

    _ssh = object()


def test_soft_block_is_downgraded_only_when_code_is_forced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一台设备：不给放行码 → 拦住；给了 → 记为 ``overridden`` 且不再拦。

    ``NO_SPACE`` 是当前唯一由检查项产出的软阻断码，用远端余量替身把它逼出来。
    这里刻意**只断言 ``NO_SPACE`` 这一项**，不断言 ``report.blocked``：本夹具没有真实
    固件文件，``firmware_exists`` 会以 ``FW_MISSING``（硬阻断）失败 —— 那是夹具的
    产物，不是被测行为。判据落在 :attr:`PreflightReport.overridden` / ``soft_failures``
    的分组结果上，正是 ``--force`` 的作用点。
    """
    from tests.conftest import make_device

    monkeypatch.setattr("firmware_manager.transport.sftp.SFTPManager", _FakeSFTP)
    device = make_device()
    host = _host()
    planner = UpgradePlanner(settings=_settings(), firmware_repo_hash=_REPO_HASH)
    entry = planner.build_selected_entry(
        host=host, device=device, manifest=_manifest(), rollback_target=None
    )
    engine = PreflightEngine(settings=_settings(), executor=_FakeExecutor())

    def report(forced: frozenset[ErrorCode]):
        return engine.run_upgrade_preflight(
            host=host,
            device=device,
            task=_task(device),
            entry=entry,
            firmware=_manifest(),
            forced_codes=forced,
        )

    blocked_report = report(frozenset())
    assert any(item.error_code is ErrorCode.NO_SPACE for item in blocked_report.soft_failures), (
        "空间不足属软阻断，未放行时必须拦住"
    )

    forced_report = report(frozenset({ErrorCode.NO_SPACE}))
    assert not any(item.error_code is ErrorCode.NO_SPACE for item in forced_report.soft_failures), (
        "显式放行后软阻断不得再拦路（否则 --force 形同虚设）"
    )
    assert any(item.error_code is ErrorCode.NO_SPACE for item in forced_report.overridden), (
        "覆盖事实必须能从报告里读出（§17.1）"
    )


def test_array_degraded_is_no_longer_forceable(tmp_path: Path) -> None:
    """``ARRAY_DEGRADED`` 自 V1.25 起是**告警**：不阻断，因此也不可（也无须）覆盖。

    它是"允许降级操作"这条口径的直接后果 —— 阵列降级不再拦路，
    ``--force ARRAY_DEGRADED`` 会被当成非法参数拒绝（不是静默忽略）。
    """
    from firmware_manager.constants import ERROR_CODES, BlockingLevel

    assert ERROR_CODES[ErrorCode.ARRAY_DEGRADED].blocking is BlockingLevel.WARNING
    assert ErrorCode.ARRAY_DEGRADED not in FORCEABLE_ERROR_CODES

    ctx = _context(tmp_path)
    device = _degraded_device()
    host = _host()
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])

    with pytest.raises(Exception):  # noqa: B017
        prepare_job(
            ctx,
            document=_document(ctx, host, device),
            hosts=[host],
            devices=[device],
            operator="tester@GERRY-PC",
            name="force-degraded",
            force_codes=frozenset({ErrorCode.ARRAY_DEGRADED}),
            force_reason=_REASON,
        )


def test_hard_block_cannot_be_forced(tmp_path: Path) -> None:
    """硬阻断混入放行码 → 引擎直接拒绝（约束 7 的第二层防护）。"""
    device = _degraded_device()
    host = _host()
    planner = UpgradePlanner(settings=_settings(), firmware_repo_hash=_REPO_HASH)
    entry = planner.build_selected_entry(
        host=host, device=device, manifest=_manifest(), rollback_target=None
    )
    with pytest.raises(Exception):  # noqa: B017
        PreflightEngine(settings=_settings()).run_upgrade_preflight(
            host=host,
            device=device,
            task=_task(device),
            entry=entry,
            firmware=_manifest(),
            forced_codes=frozenset({ErrorCode.LOCK_HELD}),
        )


# ---------------------------------------------------------------------- #
# 装配层：--force 必须在**执行前**落进 job.force_overrides
# ---------------------------------------------------------------------- #
def test_prepare_job_records_force_before_execution(tmp_path: Path) -> None:
    """``prepare_job(force_codes=…)`` 必须当场写 ``job.force_overrides``。

    执行期 :class:`TaskRunner` 只读这个字段；写在 ``finalize_job``（执行后）
    等于从未放行 —— 这正是修复前的行为。
    """
    ctx = _context(tmp_path)
    device = _degraded_device()
    host = _host()
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])
    document = _document(ctx, host, device)

    plan = prepare_job(
        ctx,
        document=document,
        hosts=[host],
        devices=[device],
        operator="tester@GERRY-PC",
        name="force-test",
        force_codes=frozenset({ErrorCode.NO_SPACE}),
        force_reason=_REASON,
    )

    recorded = plan.job.device_force_overrides(device.device_id)
    assert len(recorded) == 1, "装配期就应登记 --force，执行期才读得到"
    assert recorded[0].error_code is ErrorCode.NO_SPACE
    assert recorded[0].reason == _REASON
    # 落库也要有（执行在另一个线程，以库内为准）
    assert ctx.repo.get_job(plan.job.job_id).device_force_overrides(device.device_id)


def test_prepare_job_rejects_hard_block_force(tmp_path: Path) -> None:
    """``--force LOCK_HELD`` 必须在装配期就被拒（约束 7），而不是静默忽略。

    静默忽略最危险：运维以为"已经 force 过了"，而设备一次都没被放行。
    """
    ctx = _context(tmp_path)
    device = _degraded_device()
    host = _host()
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])

    with pytest.raises(Exception):  # noqa: B017
        prepare_job(
            ctx,
            document=_document(ctx, host, device),
            hosts=[host],
            devices=[device],
            operator="tester@GERRY-PC",
            name="force-hard",
            force_codes=frozenset({ErrorCode.LOCK_HELD}),
            force_reason=_REASON,
        )


def test_prepare_job_without_force_records_nothing(tmp_path: Path) -> None:
    """不给 ``--force`` 时不得凭空登记覆盖（覆盖项要与实际放行对得上）。"""
    ctx = _context(tmp_path)
    device = _degraded_device()
    host = _host()
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])

    plan = prepare_job(
        ctx,
        document=_document(ctx, host, device),
        hosts=[host],
        devices=[device],
        operator="tester@GERRY-PC",
        name="no-force",
    )

    assert plan.job.force_overrides == ()


# ---------------------------------------------------------------------- #
# 夹具
# ---------------------------------------------------------------------- #
def _settings():
    from firmware_manager.config import Settings

    return Settings()


def _task(device: Device):
    from firmware_manager.core.models.task import UpgradeTask

    return UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20260923T090000-GERRY-PC-001",
        host_id=device.host_id,
        device_id=device.device_id,
        pci_address=device.pci_address,
        target_version="7.20",
    )


def _manifest():
    from firmware_manager.core.models.manifest import FirmwareManifest

    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": "bcm-9440-8i-6.14-to-7.20",
            "vendor": "broadcom",
            "device_type": "raid",
            "adapter": "MockAdapter",
            "identity": {"pci": [{"vendor": "1000", "device": "10e2"}], "board_ids": ["BD01"]},
            "target_version": "7.20",
            "version": {"field": "FW Package", "regex": "FW Package\\s+([0-9.]+)"},
            "firmware": {"file": "firmware/x.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "storcli64", "min_tool_version": "007.1005", "params": {}},
            "verify": {"expected_version": "7.20"},
            # 声明回滚必须给全"仓库镜像三件套"，否则模型校验会要求改判类型 C
            # （§10.3：无镜像就不得声称支持回滚）。
            "rollback": {
                "supported": True,
                "rollback_class": "B",
                "firmware_file": "firmware/rb.bin",
                "version": "6.14",
                "sha256": "b" * 64,
            },
            "reboot_required": False,
            "risk_level": "medium",
        }
    )


def _context(tmp_path: Path):
    """装配上下文并**同时写入 Manifest**。

    ``upgrade_tasks.firmware_id`` 有外键指向 ``firmware_packages``，不先落库
    Manifest 的话，``save_task`` 会以 FOREIGN KEY 失败 —— 那与 --force 无关，
    纯粹是夹具缺一步。
    """
    from firmware_manager.cli.context import build_context

    settings = tmp_path / "settings.yaml"
    settings.write_text("execution:\n  max_hosts: 2\n", encoding="utf-8")
    ctx = build_context(settings, workspace=tmp_path / "ws")
    ctx.repo.ensure_schema()
    ctx.repo.upsert_firmware_packages([_manifest()])
    return ctx


def _document(ctx, host: Host, device: Device):
    planner = UpgradePlanner(settings=ctx.settings, firmware_repo_hash=_REPO_HASH)
    entry = planner.build_selected_entry(
        host=host, device=device, manifest=_manifest(), rollback_target=None
    )
    return planner.build_document(
        entries=[entry],
        snapshot_hash=planner.snapshot_hash([device]),
        scope_include=(f"device={device.device_id}",),
        scope_exclude=(),
        scope_hosts=(host.id,),
    )
