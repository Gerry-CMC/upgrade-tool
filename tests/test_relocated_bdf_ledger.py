"""BDF 重新枚举（同控制器换了 BDF）后的台账收敛：旧 BDF 行回收 + 当前视图隐藏。

**真实事故**（2026-12-29 现场）：PCIe Switch 升级成功并验证通过，但刷完重枚举把
BDF 从 ``0000:23:00.0`` 挪到 ``0000:2f:00.0``。下一轮「一键升级」在 ② 生成计划前
会重新扫描（确实重新发现了，实测=new BDF），但：

* ``upsert_devices`` 按 ``(host_id, pci_address)`` 匹配 → 新 BDF 新建一行，旧 BDF
  行留下（旧行被上一轮成功的 Job/Task 引用，外键护栏删不掉）；
* 旧行的回收逻辑只认「无 BDF 的旧形态行」，两行都带 BDF 时明确交给上层判 STALE_PLAN；
* 计划取数 ``devices_of`` 把两行都读出来 → 规划器按 Serial 合并成"同一张物理卡的
  两个控制器"，主条目按 device_id 字典序取到**旧 BDF 行**；
* 执行期重新发现到 2f 行、身份校验失败 → ``STALE_PLAN``：「身份不符：
  pci_address 计划=0000:23:00.0 实测=0000:2f:00.0」。

判据：同主机 + 同非空 ``serial`` + 同非空 ``controller_index_raw``（真多控制器卡
别名不同：c0/c1、psw0/psw1）+ 不同 ``pci_address`` = 同一控制器的旧 BDF 残留。
工厂默认 SN 会被多台交换机共用，故**必须**同时看控制器别名，不能只看 Serial。
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.failure_scenario


@pytest.fixture()
def repo(tmp_path: Path, settings_path):
    from firmware_manager.config import load_settings
    from firmware_manager.database.engine import Database
    from firmware_manager.database.repository import Repository

    database = Database(tmp_path / "fm.db", load_settings(settings_path))
    database.create_all()
    return Repository(database)


def _device(*, device_id: str, host_id: str = "srv-003", pci: str = "0000:41:00.0", **extra):
    from firmware_manager.constants import DeviceType
    from firmware_manager.core.models.device import Device

    return Device(
        device_id=device_id,
        host_id=host_id,
        device_type=DeviceType.SWITCH,
        vendor="Stars",
        model="C82 PSW 63104",
        pci_address=pci,
        **extra,
    )


def _seed_host(repo, host_id: str = "srv-003") -> None:
    from firmware_manager.core.models.host import Host

    repo.upsert_host(Host(id=host_id, address="10.0.0.9", username="root"))


def _reference_by_task(repo, device_id: str, host_id: str = "srv-003") -> None:
    from datetime import datetime, timezone

    from firmware_manager.database.orm import UpgradeJobRow, UpgradeTaskRow

    session = repo._db.session()
    session.add(
        UpgradeJobRow(
            job_id="JOB-1",
            name="t",
            created_at=datetime.now(timezone.utc),
            created_by="tester",
            controller_host="ctrl",
        )
    )
    session.add(
        UpgradeTaskRow(job_id="JOB-1", device_id=device_id, host_id=host_id, task_id="TASK-001")
    )
    session.commit()


def test_relocated_bdf_retires_old_row_same_controller_alias(repo) -> None:
    """同 Serial + 同控制器别名换 BDF → 写侧回收旧 BDF 行，台账只剩新行。"""
    _seed_host(repo)
    repo.upsert_devices(
        [
            _device(
                device_id="d-0000_23_00_0-P020100110000000",
                pci="0000:23:00.0",
                serial="P020100110000000",
                controller_index_raw="psw0",
            )
        ]
    )
    repo.upsert_devices(
        [
            _device(
                device_id="d-0000_2f_00_0-P020100110000000",
                pci="0000:2f:00.0",
                serial="P020100110000000",
                controller_index_raw="psw0",
            )
        ]
    )

    assert [d.device_id for d in repo.all_devices()] == ["d-0000_2f_00_0-P020100110000000"]


def test_relocated_bdf_hides_task_referenced_old_row_from_devices_of(repo) -> None:
    """旧 BDF 行被历史 Task 引用删不掉 → 台账保留，但 ``devices_of`` / ``current_devices`` 隐藏。"""
    _seed_host(repo)
    repo.upsert_devices(
        [
            _device(
                device_id="d-0000_23_00_0-P020100110000000",
                pci="0000:23:00.0",
                serial="P020100110000000",
                controller_index_raw="psw0",
            )
        ]
    )
    _reference_by_task(repo, "d-0000_23_00_0-P020100110000000")
    repo.upsert_devices(
        [
            _device(
                device_id="d-0000_2f_00_0-P020100110000000",
                pci="0000:2f:00.0",
                serial="P020100110000000",
                controller_index_raw="psw0",
            )
        ]
    )

    # 历史台账：两行都在（报告 / 编排按 device_id 回查历史 Task 设备不受影响）。
    assert sorted(d.device_id for d in repo.all_devices()) == [
        "d-0000_23_00_0-P020100110000000",
        "d-0000_2f_00_0-P020100110000000",
    ]
    # 当前设备视图：只剩新 BDF 行 → 计划条目不会再取到旧 BDF → 身份校验不再 STALE_PLAN。
    assert [d.device_id for d in repo.devices_of("srv-003")] == ["d-0000_2f_00_0-P020100110000000"]
    assert [d.device_id for d in repo.current_devices()] == ["d-0000_2f_00_0-P020100110000000"]


def test_multi_controller_card_keeps_both_aliases(repo) -> None:
    """真多控制器卡（同 Serial、不同别名 c0/c1）→ 不得当作旧 BDF 残留隐藏。"""
    _seed_host(repo)
    repo.upsert_devices(
        [
            _device(
                device_id="d-0000_41_00_0-SER1-c0",
                pci="0000:41:00.0",
                serial="SER1",
                controller_index_raw="c0",
            ),
            _device(
                device_id="d-0000_42_00_0-SER1-c1",
                pci="0000:42:00.0",
                serial="SER1",
                controller_index_raw="c1",
            ),
        ]
    )

    assert sorted(d.pci_address for d in repo.all_devices()) == ["0000:41:00.0", "0000:42:00.0"]
    assert sorted(d.pci_address for d in repo.devices_of("srv-003")) == [
        "0000:41:00.0",
        "0000:42:00.0",
    ]


def test_relocated_bdf_tie_timestamp_keeps_both_rows(repo) -> None:
    """``discovered_at`` 缺失或并列时整组不动（宁可判不出来，也不误藏当前设备）。"""
    from firmware_manager.database.orm import DeviceRow

    _seed_host(repo)
    repo.upsert_devices(
        [
            _device(
                device_id="d-0000_23_00_0-P020100110000000",
                pci="0000:23:00.0",
                serial="P020100110000000",
                controller_index_raw="psw0",
            )
        ]
    )
    # 绕过写侧回收，手工塞入一条与现有行 discovered_at 完全相同的旧 BDF 行。
    session = repo._db.session()
    new_row = session.get(DeviceRow, "d-0000_23_00_0-P020100110000000")
    stamp = new_row.discovered_at
    session.add(
        DeviceRow(
            device_id="d-0000_2f_00_0-P020100110000000",
            host_id="srv-003",
            device_type="switch",
            vendor="Stars",
            model="C82 PSW 63104",
            serial="P020100110000000",
            pci_address="0000:2f:00.0",
            controller_mode="UNKNOWN",
            is_boot_device="unknown",
            controller_index_raw="psw0",
            health="UNKNOWN",
            discovered_at=stamp,
        )
    )
    session.commit()

    assert sorted(d.device_id for d in repo.devices_of("srv-003")) == [
        "d-0000_23_00_0-P020100110000000",
        "d-0000_2f_00_0-P020100110000000",
    ]
