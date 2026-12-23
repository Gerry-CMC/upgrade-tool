"""``upsert_devices`` —— 同一张卡被两条发现路径命名时不得变成两行。

**真实事故**（现场验证时撞出来的）：目标机上装了厂商 CLI 与只有 ``lspci`` 两条路径
能拿到的信息不一样，而 ``device_id`` 按 ``BDF → serial → board_id`` 优先级派生 ——
于是同一张卡先入了个 ``d-0000_41_00_0``，后到的 ``d-0000_41_00_0-S123...`` 就成了
第二行，直接撞 ``devices`` 表上的 ``UNIQUE(host_id, pci_address)``（§8 R1），
整批扫描以 ``IntegrityError`` 收场。现场表现是"扫描/生成计划直接报数据库错误"。

正确语义：**BDF 是身份，device_id 是名字**（PRD §8 / §9.3）—— 同一台主机上的同一个
PCI 地址就是同一张卡，插槽没变就不该换身份。本文件锁住这条语义。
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
    database.create_all()  # 建表：Repository 不负责 DDL，生产里由 AppContext 建
    return Repository(database)


def _device(*, device_id: str, host_id: str = "srv-003", pci: str = "0000:41:00.0", **extra):
    from firmware_manager.constants import DeviceType
    from firmware_manager.core.models.device import Device

    return Device(
        device_id=device_id,
        host_id=host_id,
        device_type=DeviceType.HBA,
        vendor="Linkdata",
        model="2230-18i",
        pci_address=pci,
        **extra,
    )


def _seed_host(repo, host_id: str = "srv-003") -> None:
    from firmware_manager.core.models.host import Host

    repo.upsert_host(Host(id=host_id, address="10.0.0.9", username="root"))


def test_same_pci_from_two_discovery_paths_stays_one_row(repo) -> None:
    """先入 ``lspci`` 派生的 id，再入带序列号的 id → **仍是同一行**，不撞唯一索引。"""
    _seed_host(repo)
    repo.upsert_devices([_device(device_id="d-0000_41_00_0")])
    repo.upsert_devices(
        [_device(device_id="d-0000_41_00_0-S123178261000005", serial="S123178261000005")]
    )

    devices = repo.all_devices()
    assert len(devices) == 1, "同一 BDF 被写成了两行"
    # 沿用**先入库的那个身份**：插槽没变，名字就不该变。
    assert devices[0].device_id == "d-0000_41_00_0"
    # 但描述字段要跟着最新一次发现更新（序列号这次读到了）。
    assert devices[0].serial == "S123178261000005"


def test_upsert_is_idempotent_for_the_same_device(repo) -> None:
    """同一台设备反复入库不产生新行（扫描可以一天跑很多次）。"""
    _seed_host(repo)
    for _ in range(3):
        repo.upsert_devices([_device(device_id="d-0000_41_00_0")])

    assert len(repo.all_devices()) == 1


def test_different_hosts_may_share_the_same_bdf(repo) -> None:
    """两台机器上都有 ``0000:41:00.0`` 是完全正常的 —— 唯一约束带 ``host_id``。"""
    for host_id in ("srv-001", "srv-002"):
        _seed_host(repo, host_id)
        repo.upsert_devices([_device(device_id=f"{host_id}-d41", host_id=host_id)])

    assert len(repo.all_devices()) == 2
    assert {d.host_id for d in repo.all_devices()} == {"srv-001", "srv-002"}


def test_device_without_pci_address_falls_back_to_device_id(repo) -> None:
    """读不到 BDF 时退回按 ``device_id`` 匹配（行为与从前一致，不因此多写一行）。"""
    _seed_host(repo)
    repo.upsert_devices([_device(device_id="d-serial-only", pci=None)])
    repo.upsert_devices([_device(device_id="d-serial-only", pci=None)])

    assert [d.device_id for d in repo.all_devices()] == ["d-serial-only"]


def test_a_real_card_move_reuses_the_slot_identity_only_after_pci_changes(repo) -> None:
    """换槽位 = 换了 BDF：新位置建新行，旧位置的行仍然在（由上层判 STALE_PLAN）。"""
    _seed_host(repo)
    repo.upsert_devices([_device(device_id="d-0000_41_00_0")])
    repo.upsert_devices([_device(device_id="d-0000_42_00_0", pci="0000:42:00.0")])

    assert sorted(d.pci_address for d in repo.all_devices()) == ["0000:41:00.0", "0000:42:00.0"]


def test_clear_devices_removes_all_rows_and_reports_count(repo) -> None:
    """无 Task 引用时 ``clear_devices`` 清光设备台账并返回删除条数。"""
    for host_id in ("srv-001", "srv-002"):
        _seed_host(repo, host_id)
        repo.upsert_devices([_device(device_id=f"{host_id}-d41", host_id=host_id)])

    assert repo.clear_devices() == 2
    assert repo.all_devices() == []
    # 再扫一次从干净台账起步：不会与旧行撞身份。
    repo.upsert_devices([_device(device_id="srv-001-d41", host_id="srv-001")])
    assert [d.device_id for d in repo.all_devices()] == ["srv-001-d41"]


def test_clear_devices_on_empty_table_is_a_noop(repo) -> None:
    """空台账上调用不报错、返回 0（启动时首次拉起 GUI 就是这个场景）。"""
    assert repo.clear_devices() == 0
    assert repo.all_devices() == []


def test_clear_devices_leaves_hosts_untouched(repo) -> None:
    """只删 ``devices`` 表：主机行必须原样保留（不得误伤其他表）。"""
    from firmware_manager.database.orm import HostRow

    _seed_host(repo, "srv-003")
    repo.upsert_devices([_device(device_id="d-0000_41_00_0")])

    repo.clear_devices()

    assert repo.all_devices() == []
    session = repo._db.session()
    assert session.get(HostRow, "srv-003") is not None


def test_clear_devices_keeps_devices_referenced_by_tasks(repo) -> None:
    """被历史 Task 引用的设备不得删（``devices.device_id`` 被 ``upgrade_tasks`` 外键指向）。

    正是"点清空报 ``FOREIGN KEY constraint failed``"的回归：``clear_devices`` 必须只删
    未被引用的扫描残留行，保留 Task 依赖的设备。
    """
    from datetime import datetime, timezone

    from firmware_manager.database.orm import UpgradeJobRow, UpgradeTaskRow

    _seed_host(repo, "srv-003")
    repo.upsert_devices(
        [
            _device(device_id="d-flashed", pci="0000:41:00.0"),
            _device(device_id="d-stale", pci="0000:42:00.0"),
        ]
    )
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
        UpgradeTaskRow(job_id="JOB-1", device_id="d-flashed", host_id="srv-003", task_id="TASK-001")
    )
    session.commit()

    # 只删没被 Task 引用的那条；被引用的 d-flashed 保留。
    assert repo.clear_devices() == 1
    assert [d.device_id for d in repo.all_devices()] == ["d-flashed"]


# ======================================================================
# 身份锚点升级（IB 挂 PCI 后 s-<serial> → d-<bdf>-<serial>）的残留回收
# ======================================================================
def test_anchor_upgrade_from_serial_to_pci_retires_stale_row(repo) -> None:
    """IB 挂 PCI 后同一张卡的 ``s-<serial>`` 旧行被回收，只剩 ``d-<bdf>`` 新行。

    否则旧行 ``pci_address`` 为空、永远匹配不到新行 → 一张卡两行，生成计划时被当成两台。
    """
    _seed_host(repo)
    # 改动前：只有 Serial、无 BDF → device_id = s-<serial>
    repo.upsert_devices([_device(device_id="s-SER1", pci=None, serial="SER1")])
    assert [d.device_id for d in repo.all_devices()] == ["s-SER1"]
    # 改动后：同一张卡带上 BDF → device_id = d-<bdf>-<serial>
    repo.upsert_devices(
        [_device(device_id="d-0000_41_00_0-SER1", pci="0000:41:00.0", serial="SER1")]
    )

    devices = repo.all_devices()
    assert [d.device_id for d in devices] == ["d-0000_41_00_0-SER1"], (
        "旧 s- 行未被回收 → 一张卡两行"
    )
    assert devices[0].pci_address == "0000:41:00.0"


def test_anchor_upgrade_keeps_task_referenced_stale_row(repo) -> None:
    """旧 s- 行被历史 Task 引用时不删（外键护栏），新行照常入库且不报错。"""
    from datetime import datetime, timezone

    from firmware_manager.database.orm import UpgradeJobRow, UpgradeTaskRow

    _seed_host(repo)
    repo.upsert_devices([_device(device_id="s-SER1", pci=None, serial="SER1")])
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
        UpgradeTaskRow(job_id="JOB-1", device_id="s-SER1", host_id="srv-003", task_id="TASK-001")
    )
    session.commit()

    repo.upsert_devices(
        [_device(device_id="d-0000_41_00_0-SER1", pci="0000:41:00.0", serial="SER1")]
    )

    assert sorted(d.device_id for d in repo.all_devices()) == [
        "d-0000_41_00_0-SER1",
        "s-SER1",
    ], "被引用的旧行必须保留（历史证据），且不因外键报错"


def test_anchor_upgrade_does_not_merge_a_real_slot_move(repo) -> None:
    """同 Serial 但两行都带 BDF（真挪了插槽）→ 不回收，两行并存（交给上层判 STALE_PLAN）。"""
    _seed_host(repo)
    repo.upsert_devices(
        [_device(device_id="d-0000_41_00_0-SER1", pci="0000:41:00.0", serial="SER1")]
    )
    repo.upsert_devices(
        [_device(device_id="d-0000_42_00_0-SER1", pci="0000:42:00.0", serial="SER1")]
    )

    assert sorted(d.pci_address for d in repo.all_devices()) == ["0000:41:00.0", "0000:42:00.0"]


def test_rescan_retires_stale_row_after_pci_row_already_exists(repo) -> None:
    """``d-<bdf>`` 行已存在时，重扫仍要回收残留的 ``s-<serial>`` 行。

    旧写法只在 ``row is None``（新建行）分支里回收：``d-`` 行一旦已入库，后续扫描按
    ``pci`` 命中既有行 → 回收永不触发 → 首轮没清干净的 ``s-`` 残留就此长存，同一张卡
    被反复当成两台。回收必须对每一台带 ``pci`` + ``serial`` 的设备都执行。
    """
    _seed_host(repo)
    repo.upsert_devices(
        [_device(device_id="d-0000_41_00_0-SER1", pci="0000:41:00.0", serial="SER1")]
    )
    # 模拟"改动前那轮遗留、当时没被回收"的 s- 行（无 BDF、未被 Task 引用）。
    repo.upsert_devices([_device(device_id="s-SER1", pci=None, serial="SER1")])
    assert sorted(d.device_id for d in repo.all_devices()) == [
        "d-0000_41_00_0-SER1",
        "s-SER1",
    ]

    # 重扫同一张卡：d- 行按 pci 命中既有行（非新建），回收仍须触发。
    repo.upsert_devices(
        [_device(device_id="d-0000_41_00_0-SER1", pci="0000:41:00.0", serial="SER1")]
    )
    assert [d.device_id for d in repo.all_devices()] == ["d-0000_41_00_0-SER1"], (
        "d- 行已存在时未回收残留 s- 行 → 一张卡两行"
    )


def test_devices_of_hides_superseded_row_even_when_task_referenced(repo) -> None:
    """被历史 Task 引用而删不掉的 ``s-`` 残留行，读侧 ``devices_of`` 仍须隐藏它。

    现场事故：IB 挂 PCI 前扫出的 ``s-<serial>`` 行被一轮"当成两台"的升级引用，写侧回收
    因外键护栏删不掉；只要 ``devices_of``（生成计划 / 分发范围的唯一设备源）还把它读出来，
    计划就会把同一张物理卡刷两次。台账（``all_devices``）保留两行供历史回查。
    """
    from datetime import datetime, timezone

    from firmware_manager.database.orm import UpgradeJobRow, UpgradeTaskRow

    _seed_host(repo)
    repo.upsert_devices([_device(device_id="s-SER1", pci=None, serial="SER1")])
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
        UpgradeTaskRow(job_id="JOB-1", device_id="s-SER1", host_id="srv-003", task_id="TASK-001")
    )
    session.commit()
    repo.upsert_devices(
        [_device(device_id="d-0000_41_00_0-SER1", pci="0000:41:00.0", serial="SER1")]
    )

    # 历史台账：两行都在（all_devices 不过滤，报告 / 编排仍能按 device_id 回查 s- 设备）。
    assert sorted(d.device_id for d in repo.all_devices()) == [
        "d-0000_41_00_0-SER1",
        "s-SER1",
    ]
    # 当前设备视图：只剩 d- 行，计划据此生成，不会再当成两台。
    assert [d.device_id for d in repo.devices_of("srv-003")] == ["d-0000_41_00_0-SER1"]
