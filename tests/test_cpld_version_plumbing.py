"""CPLD 实测版本的**贯通**：Adapter 解析 → 发现层 → 设备表 → 任务基准。

**真实事故**（2026-10-16，`JOB-20261016T060701-GERRY-PC-001`，srv-004 / 2230-10i）：
`ps3cli /call show all` 里明明写着 `CPLD Version = V10`，目标也是 `V10`，升级却以
`VERIFY_VERSION_MISMATCH`（实测 未知）收场。根因不是一个 bug，而是**同一条数据流上
三处各丢一次**该字段：

1. `DiscoveryEngine._DEVICE_FIELDS` 白名单漏登记 → `_to_device` 静默丢弃；
2. `DeviceRow` / `_device_columns` / `_device_from_row` 缺列与映射 → 库里恒为空；
3. 执行期 `device_update` 只写旧单值键 `current_version`（语义恒为**固件版本**），
   单组件的"只升 CPLD" Task 于是把固件版本写成 CPLD 的实测值与升级前基准。

本文件沿**同一条数据流**逐段钉住；任一段再漏一次，这里都会变红。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from firmware_manager.config import Settings
from firmware_manager.constants import Component, DeviceType, ErrorCode, TaskFsmState
from firmware_manager.core.executor.runner import TaskRunner, route_legacy_component_keys
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.plan import ComponentPlan, UpgradePlanEntry
from firmware_manager.core.models.task import TaskComponent, UpgradeTask
from firmware_manager.core.planner.consistency import PlanConsistencyCheck
from firmware_manager.core.preflight.checks import PreflightEngine
from firmware_manager.hashing import sha256_file
from firmware_manager.paths import Layout

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20261016T060701-GERRY-PC-001"
_HOST_ID = "srv-004"
_DEVICE_ID = "d-0000_a8_00_0-P020100400000005"

#: 真机 `ps3cli /call show all` 的控制器块（2026-10-16 现场日志，2230-10i / c6）。
#: 关键就在 `CPLD Version       = V10` 这一行 —— 它一直都在，只是被丢掉了。
_SHOW_ALL_BLOCK = """\\
Controller = 6
    Status      = Success
    Description = None
    Basics:
    ------
        Controller                   = 6
        Brand                        = Linkdata
        Product Name                 = 2230-10i
        Serial Number                = P020100400000005
    Version:
    -------
        Firmware Version   = 2.10.0.7
        CPLD Version       = V10
    Bus:
    ---
        PCI Address      = 0000:a8:00.0
        Vendor ID        = 0x1ff2
        Device ID        = 0x20a2
"""


def _adapter():
    from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter

    return LinkdataRAIDAdapter(ssh=None, sftp=None, executor=None)


def _raw_device() -> dict:
    parsed = _adapter()._parse_controller_block(_SHOW_ALL_BLOCK, boot_bdfs=set())
    assert parsed is not None
    return parsed


def _live_device() -> Device:
    return Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=DeviceType.RAID,
        vendor="Linkdata",
        model="2230-10i",
        pci_address="0000:a8:00.0",
        firmware_version="2.10.0.7",
        cpld_version="V10",
        adapter="LinkdataRAIDAdapter",
    )


# ======================================================================
# ① Adapter 解析
# ======================================================================
def test_adapter_reads_cpld_version_from_show_all() -> None:
    """Adapter 本来就解析得出来 —— 丢掉它的是后面几层。"""
    raw = _raw_device()
    assert raw["cpld_version"] == "V10"
    assert raw["firmware_version"] == "2.10.0.7"


# ======================================================================
# ② 发现层（_DEVICE_FIELDS 白名单）
# ======================================================================
def test_discovery_keeps_cpld_version_instead_of_dropping_it() -> None:
    """`_DEVICE_FIELDS` 漏登记时，`_to_device` 会把 `cpld_version` 静默吃掉。

    `Device.version_of(CPLD)` 是校验引擎唯一的取值入口 —— 它返回 `None`，升级后的
    版本校验就必然以「实测 未知」失败，而设备输出里那个版本号始终都在。
    """
    from firmware_manager.core.discovery.engine import DiscoveryEngine

    engine = DiscoveryEngine(
        host=Host(id=_HOST_ID, address="10.0.0.1", username="root", password="pw"),
        settings=Settings(),
    )
    devices = engine.to_devices([_raw_device()], adapter_name="LinkdataRAIDAdapter")

    assert devices[0].cpld_version == "V10"
    assert devices[0].version_of(Component.CPLD) == "V10"
    assert devices[0].version_of(Component.FIRMWARE) == "2.10.0.7"


# ======================================================================
# ③ 设备表（列 + 映射 + 旧库补列）
# ======================================================================
@pytest.fixture()
def database(tmp_path: Path, settings_path):
    from firmware_manager.config import load_settings
    from firmware_manager.database.engine import Database

    db = Database(tmp_path / "fm.db", load_settings(settings_path))
    db.create_all()
    return db


@pytest.fixture()
def repo(database):
    from firmware_manager.database.repository import Repository

    return Repository(database)


def test_device_table_roundtrip_keeps_cpld_version(repo) -> None:
    """库往返不得丢字段：GUI 的「设备」页与 GUI 计划都从库里读。"""
    repo.upsert_host(Host(id=_HOST_ID, address="10.0.0.9", username="root"))
    repo.upsert_devices([_live_device()])

    stored = repo.all_devices()
    assert len(stored) == 1
    assert stored[0].cpld_version == "V10"


def test_legacy_database_gets_the_cpld_version_column(settings_path) -> None:
    """旧库缺列时必须被 `create_all` 补齐，而不是首次查询抛 `no such column`。

    现场表现是"升级完这版工具，原来能用的库打不开了"——`create_all` 不会给已存在的
    表补列，所以新列必须登记进 `Database._ADDED_COLUMNS`。
    """
    import tempfile

    from firmware_manager.config import load_settings
    from firmware_manager.database.engine import Database

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "legacy.db"
        database = Database(db_path, load_settings(settings_path))
        database.create_all()
        with database.engine.connect() as conn:
            conn.execute(text("ALTER TABLE devices DROP COLUMN cpld_version"))
            conn.commit()

        database.create_all()  # 幂等：再跑一次应把列补回来
        with database.engine.connect() as conn:
            columns = {row[1] for row in conn.execute(text("PRAGMA table_info(devices)"))}
        assert "cpld_version" in columns
        database.dispose()


# ======================================================================
# ④ 执行期：旧单值键的归属
# ======================================================================
def test_legacy_keys_are_not_folded_into_a_cpld_component() -> None:
    """旧单值键带**固件语义**，落点不是固件主体时一律丢弃 —— 留空好过写错。"""
    task = UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        components=(TaskComponent(component=Component.CPLD, target_version="V10"),),
    )
    updates: dict[str, object] = {"current_version": "2.10.0.7", "original_version": "2.10.0.7"}

    route_legacy_component_keys(task, updates)

    item = updates["components"][0]
    assert item.current_version is None, "固件版本被写进了 CPLD 的实测值"
    assert item.original_version is None, "固件版本被写进了 CPLD 的升级前基准"
    assert item.target_version == "V10", "目标版本没有固件语义，照常并入"


def _runner(tmp_path: Path) -> TaskRunner:
    return TaskRunner(
        job=UpgradeJob(
            job_id=_JOB_ID,
            name="cpld-plumbing",
            created_by="tester@GERRY-PC",
            controller_host="GERRY-PC",
            created_at=datetime.now(timezone.utc),
            host_ids=(_HOST_ID,),
        ),
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=_live_device(),
        settings=Settings(),
        state=None,  # 不落库：`_transition` 无 StateManager 时照样过 FSM 校验
        repo=None,
        layout=Layout(root=tmp_path),
    )


def _discovered(tmp_path: Path, *components: TaskComponent) -> UpgradeTask:
    task = UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        state=TaskFsmState.DISCOVERING,
        components=components,
    )
    return _runner(tmp_path)._transition(
        task,
        to_state=TaskFsmState.MATCHING,
        message="发现完成",
        device_update=_live_device(),
    )


def test_cpld_only_task_takes_its_baseline_from_cpld_version(tmp_path: Path) -> None:
    """只升 CPLD：实测值与升级前基准都必须取 `cpld_version`，不是固件版本。

    修复前这里得到 `2.10.0.7` —— 报告里「CPLD 升级前基准」显示一个固件号，且
    「已刷写、尚未激活」的归因提示永远对不上（它拿实测值比这个错基线），现场只看到
    一句"实测 未知"，既没有下一步也无法与"刷写其实没成功"区分。
    """
    out = _discovered(tmp_path, TaskComponent(component=Component.CPLD, target_version="V10"))

    item = out.components[0]
    assert item.current_version == "V10"
    assert item.original_version == "V10"


def test_pair_task_keeps_firmware_baseline_and_fills_cpld(tmp_path: Path) -> None:
    """CPLD + 固件同升：旧键的归属不变（固件主体），CPLD 另外拿自己的读数。

    修复前这条路径还会直接抛 `ValueError`（`task.original_version` 在双组件下是
    **报错**而不是 `None`）—— 同升功能在发现后的第一次转移就走不出去。
    """
    out = _discovered(
        tmp_path,
        TaskComponent(component=Component.CPLD, target_version="V18"),
        TaskComponent(component=Component.FIRMWARE, target_version="2.10.0.9"),
    )

    by_component = {item.component: item for item in out.components}
    firmware = by_component[Component.FIRMWARE]
    cpld = by_component[Component.CPLD]
    assert (firmware.current_version, firmware.original_version) == ("2.10.0.7", "2.10.0.7")
    assert (cpld.current_version, cpld.original_version) == ("V10", "V10")


def test_planned_baseline_is_never_overwritten_by_the_measured_version(tmp_path: Path) -> None:
    """计划期锁定的升级前基准不得被实测值覆盖：设备可能已经被刷过了。"""
    out = _discovered(
        tmp_path,
        TaskComponent(
            component=Component.CPLD,
            current_version="V01",
            original_version="V01",
            target_version="V10",
        ),
    )

    item = out.components[0]
    assert item.current_version == "V10"
    assert item.original_version == "V01"


# ======================================================================
# ⑤ 崩溃恢复 / 计划哈希复核 / CLI 任务表 —— 同一条链路的最后三个出口
# ======================================================================
def _recovery_runner():
    from types import SimpleNamespace

    from firmware_manager.core.state.recovery import RecoveryRunner

    return RecoveryRunner(state=SimpleNamespace(), settings=Settings())


def _pair_task(**firmware_overrides) -> UpgradeTask:
    """CPLD + 固件同升的 Task（固件为主体，CPLD 已到目标）。"""
    firmware: dict = {
        "component": Component.FIRMWARE,
        "current_version": "2.10.0.7",
        "original_version": "2.10.0.7",
        "target_version": "2.10.0.9",
    }
    firmware.update(firmware_overrides)
    return UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        state=TaskFsmState.MATCHING,
        components=(
            TaskComponent(
                component=Component.CPLD,
                current_version="V10",
                original_version="V01",
                target_version="V10",
            ),
            TaskComponent(**firmware),
        ),
    )


def test_recovery_reads_the_cpld_version_for_a_cpld_only_task() -> None:
    """崩溃恢复也必须按组件取实测版本。

    旧实现固定读 ``device.firmware_version``：只升 CPLD 的 Task 会拿固件版本
    （2.10.0.7）去比 CPLD 的目标（V10），于是**其实已经升成功的设备**在崩溃重启后
    被判"未知中间态、转人工介入"。恢复判定是崩溃后唯一的真相入口（§15.1）。
    """
    from firmware_manager.core.state.recovery import RecoveryAction

    task = UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        components=(TaskComponent(component=Component.CPLD, target_version="V10"),),
    )
    plan = _recovery_runner().decide(task, live_device=_live_device())

    assert plan.action is RecoveryAction.MARK_SUCCESS, plan.reason
    assert plan.observed_version == "V10"


def test_recovery_requires_every_component_to_reach_its_target() -> None:
    """同升时"有一个没到目标"就不是成功 —— 否则 CPLD 没刷成会被判成成功。"""
    from firmware_manager.core.state.recovery import RecoveryAction

    plan = _recovery_runner().decide(_pair_task(), live_device=_live_device())

    assert plan.action is RecoveryAction.NEED_MANUAL, plan.reason
    assert "CPLD" in plan.reason and "固件" in plan.reason


def test_plan_guard_compares_the_component_snapshot_hash(tmp_path: Path) -> None:
    """执行前的"仓库哈希 vs Task 快照"复核也要按组件取快照。

    旧实现读单值 ``task.firmware_sha256``：双组件 Task 上直接抛（ValueError），
    而它描述的又恒是固件主体 —— 拿它去比 CPLD 的 Manifest，就是用另一个组件的
    哈希判这个组件的新鲜度。
    """
    from types import SimpleNamespace

    runner = _runner(tmp_path)
    runner._entry = None
    runner._manifest = SimpleNamespace(
        component=Component.FIRMWARE,
        id="fw-2.10.0.9",
        target_version="2.10.0.9",
        firmware=SimpleNamespace(sha256="a" * 64),
    )
    runner._repo_file_sha256 = lambda manifest: "A" * 64

    stale = runner._plan_guard(_pair_task(image_sha256="b" * 64))
    assert stale.state is TaskFsmState.STALE_PLAN

    fresh = runner._plan_guard(_pair_task(image_sha256="a" * 64))
    assert fresh.state is TaskFsmState.PREFLIGHT


def test_cli_task_row_keeps_the_legacy_shape_and_adds_a_component_line() -> None:
    """CLI 任务表：单组件逐字不变，同升不再因单值视图而崩。"""
    from firmware_manager.cli.upgrade import _task_table_lines

    single = UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        state=TaskFsmState.MATCHING,
        components=(
            TaskComponent(component=Component.CPLD, current_version="V01", target_version="V10"),
        ),
    )
    lines = _task_table_lines(single)
    assert len(lines) == 1
    assert lines[0] == (
        f"  {_HOST_ID:<16} {_DEVICE_ID:<28} {'V01':<12} → "
        f"{'V10':<12} {TaskFsmState.MATCHING.value:<24} {'-':<18} -"
    )

    pair_lines = _task_table_lines(_pair_task())
    assert len(pair_lines) == 2
    assert pair_lines[1].startswith("      └ 组件：")
    assert "CPLD" in pair_lines[1] and "固件" in pair_lines[1]


# ======================================================================
# ⑥ 界面行 / 进度快照 —— 同一条链路的两个**只读**出口
# ======================================================================
def test_gui_task_row_renders_both_components_instead_of_crashing() -> None:
    """GUI 任务行不再读单值视图：双组件既不崩，两个版本号也都上得了那一格。

    修复前 ``_task_row`` 走 ``getattr(task, "current_version", "")`` —— 缺省值兜不住
    一个**会抛异常**的 property，双组件计划一进 ``roster.emit`` 就把 Worker 打死
    （2026-10-16 实测：``TASK-001: 本条有 2 个组件…``）。
    """
    pytest.importorskip("PySide6", reason="gui.workers 依赖 Qt 信号基类")
    from gui.workers import _task_row

    row = _task_row(_pair_task())

    assert row["current_version"] == "CPLD V10；固件 2.10.0.7"
    assert row["original_version"] == "CPLD V01；固件 2.10.0.7"
    assert row["target_version"] == "CPLD V10；固件 2.10.0.9"


def test_gui_task_row_keeps_the_single_component_text_verbatim() -> None:
    """单组件逐字不变：现场与既有用例读的就是那个裸版本号。"""
    pytest.importorskip("PySide6", reason="gui.workers 依赖 Qt 信号基类")
    from gui.workers import _task_row

    task = UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        state=TaskFsmState.MATCHING,
        components=(
            TaskComponent(
                component=Component.CPLD,
                current_version="V10",
                original_version="V01",
                target_version="V10",
            ),
        ),
    )

    row = _task_row(task)

    assert (row["current_version"], row["original_version"], row["target_version"]) == (
        "V10",
        "V01",
        "V10",
    )


def test_progress_snapshot_of_a_pair_task_keeps_both_component_versions() -> None:
    """进度快照踩的是同一个坑：写侧一抛，整份快照（含待人工处置清单）都不落盘。

    ``record_task`` 的兜底会把异常静默吞掉（设备级快照恒不产生），``finalize_job``
    的兜底则把 Job 级 ``progress.json`` 降级成一条警告 —— 收口后「任务执行」页与
    ``job show`` 都读不到版本，而那正是现场唯一能看的两处。
    """
    from firmware_manager.core.state.progress import ProgressSnapshot

    snapshot = ProgressSnapshot.of_task(_pair_task())

    assert snapshot.current_version == "CPLD V10；固件 2.10.0.7"
    assert snapshot.original_version == "CPLD V01；固件 2.10.0.7"
    assert snapshot.target_version == "CPLD V10；固件 2.10.0.9"


def test_progress_snapshot_without_components_stays_empty() -> None:
    """0 组件（历史行 / 尚未填写）仍是空 —— 不得凭空造一个版本号出来。"""
    from firmware_manager.core.state.progress import ProgressSnapshot

    task = UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
    )

    snapshot = ProgressSnapshot.of_task(task)

    assert (snapshot.current_version, snapshot.target_version) == (None, None)


# ======================================================================
# ⑦ 执行期仍按旧单值口径消费的读点 —— 全部按「固件主体」取
# ======================================================================
def _subject_pair_entry(
    *,
    firmware_sha: str = "b" * 64,
    firmware_id: str = "fw-2.10.0.9",
    cpld_sha: str = "a" * 64,
) -> UpgradePlanEntry:
    """CPLD + 固件同升的计划条目（固件为主体，两份包各有自己的哈希与 id）。"""
    return UpgradePlanEntry(
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        action="UPGRADE",
        components=(
            ComponentPlan(
                component=Component.CPLD,
                manifest_id="cpld-1.0.0.5",
                image_sha256=cpld_sha,
                target_version="V10",
            ),
            ComponentPlan(
                component=Component.FIRMWARE,
                manifest_id=firmware_id,
                image_sha256=firmware_sha,
                target_version="2.10.0.9",
            ),
        ),
    )


def test_matching_lock_takes_the_firmware_subject_of_a_pair_task(tmp_path: Path) -> None:
    """同升 Task 进 ``MATCHING`` 不许崩：锁定的是固件主体那一份的包 id。

    修复前 ``getattr(task, "firmware_id", None)`` 在双组件上**抛**（property 的
    ``ValueError`` 不是 ``AttributeError``，缺省值兜不住）—— 系好计划的整条分支走不到。
    """
    runner = _runner(tmp_path)

    locked = runner._plan_locked_firmware_id(_pair_task(manifest_id="fw-2.10.0.9"))

    assert locked == "fw-2.10.0.9"


def test_matching_lock_keeps_a_single_cpld_task_verbatim(tmp_path: Path) -> None:
    """只升 CPLD 的单组件 Task：主体就是那一个组件，锁定 id 逐字不变（旧口径不漂移）。"""
    cpld_only = UpgradeTask(
        task_id="TASK-002",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        state=TaskFsmState.MATCHING,
        components=(TaskComponent(component=Component.CPLD, manifest_id="cpld-1.0.0.5"),),
    )

    assert _runner(tmp_path)._plan_locked_firmware_id(cpld_only) == "cpld-1.0.0.5"


def test_consistency_hash_check_covers_every_component_of_a_pair_entry() -> None:
    """§11.3 第 ④ 项**逐组件**：同升时两个锁定的包各查一份。

    只查固件主体那一份时，"CPLD 包被换掉"会静默漏过 —— 那正是本项存在的唯一理由
    （规格 §6 最要防的静默漏刷）。
    """
    checker = PlanConsistencyCheck(firmware_repo_hash="repo", snapshot_hash="snap")
    entry = _subject_pair_entry()
    fresh = {Component.CPLD: "a" * 64, Component.FIRMWARE: "b" * 64}

    assert checker.check_firmware_hashes(entry, repo_file_sha256_by_component=fresh) == []

    fw_swapped = checker.check_firmware_hashes(
        entry,
        repo_file_sha256_by_component={Component.CPLD: "a" * 64, Component.FIRMWARE: "c" * 64},
    )
    assert [item.check_index for item in fw_swapped] == [4]

    cpld_swapped = checker.check_firmware_hashes(
        entry,
        repo_file_sha256_by_component={Component.CPLD: "d" * 64, Component.FIRMWARE: "b" * 64},
    )
    assert [item.check_index for item in cpld_swapped] == [4], "CPLD 被换包必须报 STALE_PLAN"
    assert "CPLD" in cpld_swapped[0].detail

    # 两份都在仓库里读不到 → fail-closed，且**两条都报**（不短路，运维一次看清）
    missing = checker.check_firmware_hashes(entry, repo_file_sha256_by_component={})
    assert len(missing) == 2


def test_consistency_hash_check_keeps_the_single_component_wording() -> None:
    """单组件的现场文案**逐字不变**（现场与既有日志按这句话读）。"""
    checker = PlanConsistencyCheck(firmware_repo_hash="repo", snapshot_hash="snap")
    single = UpgradePlanEntry(
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        action="UPGRADE",
        components=(
            ComponentPlan(
                component=Component.FIRMWARE,
                manifest_id="fw-2.10.0.9",
                image_sha256="b" * 64,
                target_version="2.10.0.9",
            ),
        ),
    )

    unreadable = checker.check_firmware_hashes(single, repo_file_sha256_by_component={})
    assert len(unreadable) == 1
    assert unreadable[0].detail.startswith("计划锁定的固件文件不可读（firmware_id=")

    swapped = checker.check_firmware_hashes(
        single, repo_file_sha256_by_component={Component.FIRMWARE: "c" * 64}
    )
    assert len(swapped) == 1
    assert swapped[0].detail.startswith("仓库固件哈希已变：计划=")


def _lock_view(component: Component, manifest_id: str) -> SimpleNamespace:
    """预检只看 Manifest 的三个字段：``id`` / ``component`` / ``firmware.sha256``。"""
    return SimpleNamespace(id=manifest_id, component=component, firmware=SimpleNamespace(sha256=""))


def test_preflight_lock_checks_run_per_component_on_a_pair_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预检的两项锁定检查（``match_unambiguous`` / ``firmware_sha256``）**逐组件**比对。

    旧写法只取固件主体：同升时 CPLD 那一份包的"缺失 / 换包"根本得不到比对。
    """
    entry = _subject_pair_entry()
    fw = _lock_view(Component.FIRMWARE, "fw-2.10.0.9")
    cpld = _lock_view(Component.CPLD, "cpld-1.0.0.5")
    wrong_cpld = _lock_view(Component.CPLD, "cpld-9.9.9.9")

    engine = PreflightEngine(settings=Settings())
    assert engine._check_unambiguous(entry=entry, firmware=fw) is None
    assert engine._check_unambiguous(entry=entry, firmware=cpld) is None
    mismatch = engine._check_unambiguous(entry=entry, firmware=wrong_cpld)
    assert mismatch is not None
    assert mismatch.error_code is ErrorCode.AMBIGUOUS_FIRMWARE_MATCH

    fw_image = tmp_path / "2.10.0.9.bin"
    fw_image.write_bytes(b"pair-firmware")
    cpld_image = tmp_path / "cpld-V10.bin"
    cpld_image.write_bytes(b"pair-cpld")
    paths = {Component.FIRMWARE: fw_image, Component.CPLD: cpld_image}
    monkeypatch.setattr(
        PreflightEngine, "_local_firmware", lambda self, firmware: paths[firmware.component]
    )

    matched = _subject_pair_entry(
        firmware_sha=sha256_file(fw_image), cpld_sha=sha256_file(cpld_image)
    )
    assert engine._check_firmware_sha256(entry=matched, firmware=fw) is None
    assert engine._check_firmware_sha256(entry=matched, firmware=cpld) is None

    # CPLD 那一份被换包（实测文件变了、计划锁的还是旧哈希）→ 必须报。
    # 这正是"只查主体"漏掉的那一半；同时固件那一份仍应通过（逐组件互不牵连）。
    cpld_image.write_bytes(b"pair-cpld-swapped")
    stale = engine._check_firmware_sha256(entry=matched, firmware=cpld)
    assert stale is not None and stale.error_code is ErrorCode.FW_SHA256_MISMATCH
    assert engine._check_firmware_sha256(entry=matched, firmware=fw) is None
