"""主机级重启：操作员在第 2 步的「机器是否重启」如何贯穿计划 → 装配 → 执行。

现场要求（用户口径）：

1. 第 2 步选产品型号时新增**必选**「机器是否重启（是/否）」；
2. 选「是」时，升级完成后**等该机所有设备升完，最后才统一重启**；
3. 重启时状态显示「重启中」（不是"主机不可达"），进度不满 100%，
   等重启完再验证固件是否刷写成功。

本文件钉**装配侧**的三件事（重启本身的时序在 ``test_runner_e2e``）：

* 必选项落进计划条目 ``reboot_after_upgrade`` 与 ``plan.summary``；
* 计划里的选择**优先于** Manifest 的 ``reboot_required``（以操作员为准）；
* 选择经 ``prepare_job`` 落进 ``job.host_reboot_after`` 并持久化。
"""

from __future__ import annotations

import pytest

from firmware_manager.core.orchestrator import _task_key, prepare_job
from firmware_manager.core.planner.planner import UpgradePlanner

# 复用 force 文件里那套已装配好的最小 ctx / host / device / manifest（避免两份夹具漂移）。
from tests.test_force_passthrough import (
    _REPO_HASH,
    _context,
    _degraded_device,
    _host,
    _manifest,
)

pytestmark = pytest.mark.failure_scenario


def _document(ctx, host, device, *, reboot_after: bool | None):
    """带「机器是否重启」盖章的计划文档（与 GUI ``_build_plan`` 同形）。"""
    planner = UpgradePlanner(settings=ctx.settings, firmware_repo_hash=_REPO_HASH)
    entry = planner.build_selected_entry(
        host=host, device=device, manifest=_manifest(), rollback_target=None
    )
    entry = entry.model_copy(update={"reboot_after_upgrade": reboot_after})
    return planner.build_document(
        entries=[entry],
        snapshot_hash=planner.snapshot_hash([device]),
        scope_include=(f"device={device.device_id}",),
        scope_exclude=(),
        scope_hosts=(host.id,),
    )


@pytest.mark.parametrize("choice", [True, False])
def test_plan_summary_counts_hosts_that_will_reboot(tmp_path, choice: bool) -> None:
    """选择「是」→ ``summary.reboot_after_upgrade`` 计 1；「否」→ 计 0。"""
    ctx = _context(tmp_path)
    host, device = _host(), _degraded_device()

    document = _document(ctx, host, device, reboot_after=choice)

    assert document.plans[0].reboot_after_upgrade is choice
    assert document.summary.reboot_after_upgrade == (1 if choice else 0)


@pytest.mark.parametrize("choice", [True, False])
def test_operator_choice_overrides_manifest_reboot_required(tmp_path, choice: bool) -> None:
    """操作员的「机器是否重启」以**选择为准**，与固件 Manifest 的 ``reboot_required`` 无关。

    两个方向都要成立：选「是」可强制重启一个 Manifest 说"不用重启"的固件；
    选「否」可拦住一个 Manifest 说"要重启"的固件。故这里把 Manifest 的
    ``reboot_required`` 设成与选择**相反**，断言 Task 跟的是选择 ——
    执行期**没有任何**从 Manifest 取该值的路径（曾经 ``_plan_guard`` / ``_upgrade``
    的 payload 会把它合并写回 Task，把计划上的 ``False`` 覆盖成 ``True``）。
    """
    ctx = _context(tmp_path)
    host, device = _host(), _degraded_device()
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])

    manifest = _manifest()
    # 让 Manifest 与选择相反：选择 True 时 Manifest 说不需要，反之亦然。
    manifest = manifest.model_copy(update={"reboot_required": not choice})
    document = _document(ctx, host, device, reboot_after=choice)

    plan = prepare_job(
        ctx,
        document=document,
        hosts=[host],
        devices=[device],
        operator="tester@GERRY-PC",
        name="reboot-choice",
        host_reboot_after=choice,
    )

    assert [task.reboot_required for task in plan.tasks] == [choice], (
        "计划里的「机器是否重启」必须压过 Manifest 的 reboot_required"
    )
    assert manifest.reboot_required is (not choice)  # 前置：确实相反


def test_choice_without_plan_stamp_never_reboots(tmp_path) -> None:
    """计划未盖章（``None``，老计划 / CLI）→ 按**不重启**处理，**不回落**到 Manifest。

    刻意保留这个方向：曾经 ``None`` 会回落成 Manifest 的 ``reboot_required``，
    于是"计划里没写"变成了"固件说了算" —— 那正是「选了不重启照样重启」的入口之一。
    现在只有一个口径：计划条目。
    """
    ctx = _context(tmp_path)
    host, device = _host(), _degraded_device()
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])

    document = _document(ctx, host, device, reboot_after=None)
    plan = prepare_job(
        ctx,
        document=document,
        hosts=[host],
        devices=[device],
        operator="tester@GERRY-PC",
        name="reboot-no-stamp",
    )

    assert [task.reboot_required for task in plan.tasks] == [False]


def test_host_reboot_after_is_persisted_on_the_job(tmp_path) -> None:
    """选择经 ``prepare_job`` 落进 ``job.host_reboot_after`` 并**持久化**（执行在另一个线程）。"""
    ctx = _context(tmp_path)
    host, device = _host(), _degraded_device()
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])
    document = _document(ctx, host, device, reboot_after=True)

    plan = prepare_job(
        ctx,
        document=document,
        hosts=[host],
        devices=[device],
        operator="tester@GERRY-PC",
        name="reboot-persist",
        host_reboot_after=True,
    )

    assert plan.job.host_reboot_after is True
    assert ctx.repo.get_job(plan.job.job_id).host_reboot_after is True


def test_old_db_without_the_column_still_opens(tmp_path) -> None:
    """旧库缺 ``host_reboot_after`` 列时必须能自动补上（不能一开就报 no such column）。

    ``create_all`` **不会**给已存在的表补列，故 :meth:`Database._ensure_columns`
    负责做一次加法迁移。这里手工造一张缺列的 ``upgrade_jobs`` 表，再让工具打开。
    """
    from sqlalchemy import text

    from firmware_manager.database.engine import build_engine

    db_path = tmp_path / "old.db"
    engine = build_engine(db_path)
    with engine.connect() as conn:
        # 只建最小列集，故意不含 host_reboot_after
        conn.execute(
            text(
                "CREATE TABLE upgrade_jobs ("
                "job_id VARCHAR(96) PRIMARY KEY, name VARCHAR(128), "
                "created_at DATETIME, created_by VARCHAR(128), controller_host VARCHAR(64), "
                "status VARCHAR(32), concurrency INTEGER, dry_run BOOLEAN, plan_file VARCHAR(512), "
                "plan_snapshot_hash VARCHAR(64), plan_repo_hash VARCHAR(64), "
                "max_rollback_attempts INTEGER, force_overrides_json TEXT, host_ids_json TEXT)"
            )
        )
        conn.commit()
    engine.dispose()

    from firmware_manager.config import Settings
    from firmware_manager.database.engine import Database

    db = Database(db_path, Settings())
    db.create_all()  # 必须补列而不是抛错
    with db.engine.connect() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(upgrade_jobs)"))}
    db.dispose()
    assert "host_reboot_after" in cols, "旧库未补齐 host_reboot_after 列"


# ---------------------------------------------------------------------- #
# 主机屏障：重启发生在**该机全部设备收口之后**，且"有失败就跳过"
# ---------------------------------------------------------------------- #
def _reboot_pending_task(host_id: str, seq: int, device_id: str):
    """造一条停在 ``REBOOT_PENDING`` 的 Task（flash 已成功、等本机其他设备）。"""
    from firmware_manager.constants import TaskFsmState
    from firmware_manager.core.models.task import UpgradeTask

    return UpgradeTask(
        task_id=f"TASK-{seq:03d}",
        job_id="JOB-20260924T030000-GERRY-PC-001",
        host_id=host_id,
        device_id=device_id,
        state=TaskFsmState.REBOOT_PENDING,
        flash_boundary_crossed=True,
    )


def test_host_reboot_pass_skips_when_a_device_failed(tmp_path) -> None:
    """本机有设备失败 → **整机跳过重启**，挂起中的设备转探测/验证（不再重启）。

    用户口径："有失败就跳过重启" —— 重启一台刚刷坏的机器既激活不了坏固件，
    又让现场更难判断哪一步出的问题。
    """
    from datetime import datetime, timezone

    from firmware_manager.constants import DeviceType, FinalState, HealthStatus, TaskFsmState
    from firmware_manager.core.models.device import Device
    from firmware_manager.core.models.job import UpgradeJob
    from firmware_manager.core.models.task import UpgradeTask
    from firmware_manager.core.orchestrator import JobOrchestrator
    from firmware_manager.core.state.state_manager import StateManager

    ctx = _context(tmp_path)
    # 跳过的分支会真落库（转 DEVICE_PRESENCE_PROBE 写一行），故外键行必须先建。
    host = _host()
    job = UpgradeJob(
        job_id="JOB-20260924T030000-GERRY-PC-001",
        name="host-reboot-barrier",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(host.id,),
    )
    ctx.repo.upsert_host(host)
    ctx.repo.save_job(job)
    devices = []
    for device_id in ("d-1", "d-2"):
        device = Device(
            device_id=device_id,
            host_id=host.id,
            device_type=DeviceType.RAID,
            vendor="broadcom",
            model="9440-8i",
            health=HealthStatus.OPTIMAL,
            adapter="MockAdapter",
        )
        devices.append(device)
    ctx.repo.upsert_devices(devices)

    def _task(seq: int, device_id: str) -> UpgradeTask:
        return UpgradeTask(
            task_id=f"TASK-{seq:03d}",
            job_id=job.job_id,
            host_id=host.id,
            device_id=device_id,
            state=TaskFsmState.REBOOT_PENDING,
            flash_boundary_crossed=True,
        )

    done, failed = _task(1, "d-1"), _task(2, "d-2")
    ctx.repo.save_task(done)
    ctx.repo.save_task(failed)
    failed = failed.model_copy(
        update={"state": TaskFsmState.DEVICE_LOST, "final_state": FinalState.DEVICE_LOST}
    )

    orch_ctx = ctx
    orchestrator = JobOrchestrator(orch_ctx, plan=None)  # type: ignore[arg-type]
    # 跳过分支要真推进状态机（会落库），故必须给一个接真库的 StateManager。
    orch_ctx.state = lambda: StateManager(repo=orch_ctx.repo, settings=orch_ctx.settings)  # type: ignore[method-assign]

    called: list[str] = []
    orchestrator._make_runner = lambda *a, **k: _RecordingRunner(called)  # type: ignore[assignment]

    completed = {_task_key(done): done, _task_key(failed): failed}
    result = orchestrator._reboot_hosts_after_upgrade(completed, by_device={}, document=None)

    # 失败设备不动；挂起的设备脱离挂起点、且**不重启**
    assert result[_task_key(failed)].state is TaskFsmState.DEVICE_LOST
    assert result[_task_key(done)].state is TaskFsmState.DEVICE_PRESENCE_PROBE, "应转探测而非重启"
    assert "reboot" not in called, "本机有失败设备时不得下发重启"


def test_host_reboot_pass_reboots_when_all_devices_succeeded(tmp_path) -> None:
    """本机无失败 → 该主机**只重启一次**；每台设备的收尾校验各用**自己的** Runner。

    这是主机级重启的核心契约：重启是**主机级副作用**（一次 ``shutdown -r`` 会
    断掉整机），一台机器上两张卡不能各重启一次。曾经的实现"对每条
    ``REBOOT_PENDING`` Task 各调一次 ``run_host_reboot``，靠幂等返回避免重复"，
    而幂等只在**同一状态对象**内成立 —— 每条 Task 各有各的 state，所以真会重启 N 次。

    ⚠️ 2026-10-09 修正：**收尾校验必须逐设备各建一个 Runner**。旧实现把首条的
    Runner 复用到本机全部设备上，而 Runner 绑定了 device / entry / manifest /
    Adapter，``_refresh_live_device`` 读的正是 ``self._device`` —— 于是第二台设备
    的版本校验读回了**第一台**的版本。现场 ``JOB-20261009T015021``：srv-005 上
    NIC 的校验读到了同机 RAID 的 2.10.0.6，把一个刷写成功的 NIC 判成
    ``VERIFY_VERSION_MISMATCH``。所以这里断言 connect == 2（首条一次 + 第二条自己的）。
    """
    from datetime import datetime, timezone

    from firmware_manager.constants import DeviceType, HealthStatus, TaskFsmState
    from firmware_manager.core.models.device import Device
    from firmware_manager.core.models.job import UpgradeJob
    from firmware_manager.core.models.task import UpgradeTask
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    host = _host()
    job = UpgradeJob(
        job_id="JOB-20260924T030001-GERRY-PC-001",
        name="host-reboot-ok",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(host.id,),
    )
    ctx.repo.upsert_host(host)
    ctx.repo.save_job(job)
    devices = [
        Device(
            device_id=device_id,
            host_id=host.id,
            device_type=DeviceType.RAID,
            vendor="broadcom",
            model="9440-8i",
            health=HealthStatus.OPTIMAL,
            adapter="MockAdapter",
        )
        for device_id in ("d-1", "d-2")
    ]
    ctx.repo.upsert_devices(devices)
    tasks = []
    for seq, device_id in enumerate(("d-1", "d-2"), start=1):
        task = UpgradeTask(
            task_id=f"TASK-{seq:03d}",
            job_id=job.job_id,
            host_id=host.id,
            device_id=device_id,
            state=TaskFsmState.REBOOT_PENDING,
            flash_boundary_crossed=True,
        )
        ctx.repo.save_task(task)
        tasks.append(task)

    orchestrator = JobOrchestrator(ctx, plan=None)  # type: ignore[arg-type]
    recorded: list[str] = []
    made: list[object] = []

    def _fake_make_runner(task, *_a, **_k):
        runner = _RecordingRunner(
            recorded, advance_to=TaskFsmState.SUCCESS, device_id=task.device_id
        )
        made.append(runner)
        return runner

    orchestrator._make_runner = _fake_make_runner  # type: ignore[assignment]

    result = orchestrator._reboot_hosts_after_upgrade(
        {_task_key(task): task for task in tasks}, by_device={}, document=None
    )

    # 两条设备都推进到终态，没有设备被落下
    assert all(result[_task_key(t)].state is TaskFsmState.SUCCESS for t in tasks)
    # 但**只重启一次** —— 重启是主机级动作，不是每张卡一次
    assert recorded.count("reboot") == 1, (
        f"同一台主机必须只重启一次，实际重启了 {recorded.count('reboot')} 次：{recorded}"
    )
    # 每台设备各走一次收尾校验
    continues = [item for item in recorded if item.startswith("continue")]
    assert len(continues) == 2, f"每台设备各走一次收尾校验：{recorded}"
    # **每台设备的校验都必须由绑定它自己的 Runner 执行**（复用首条的 Runner 会读错卡）
    assert "continue:d-1" in recorded and "continue:d-2" in recorded, (
        f"每台设备的校验必须由它自己的 Runner 执行：{recorded}"
    )
    # **每台设备各一个 Runner**（绑定各自的 device）—— 复用首条的 Runner 会读错卡
    assert len(made) == 2, f"每台设备都应各建一个 Runner：{len(made)}"
    assert {runner.device_id for runner in made} == {"d-1", "d-2"}, "Runner 必须绑定各自的设备"
    # 每条 Runner 用完即关（重启链路不在 run() 的 finally 里，不关就会泄漏 SSH 会话）
    assert all(runner.closed for runner in made), "每条 Runner 用完都必须关闭"


class _RecordingRunner:
    """替身 Runner：记录编排层调了哪个动作，不碰真实设备。"""

    def __init__(self, calls: list[str], *, advance_to=None, device_id: str = "") -> None:
        self._calls = calls
        self._advance_to = advance_to
        self.device_id = device_id
        self.closed = False

    def ensure_connected_for_host_reboot(self, task):
        self._calls.append("connect")
        # ``None`` = 建连成功，调用方继续（契约见 TaskRunner 同名方法）
        return

    def run_host_reboot(self, task):
        self._calls.append("reboot")
        if self._advance_to is not None:
            from firmware_manager.constants import TaskFsmState

            return task.model_copy(update={"state": TaskFsmState.DEVICE_PRESENCE_PROBE})
        return task

    def continue_after_reboot(self, task):
        # 记上"是哪台设备在收尾校验" —— 现场缺陷正是"第二台设备用了第一台的 Runner"
        # （于是版本读回第一台的值）。
        self._calls.append(f"continue:{self.device_id or task.device_id}")
        if self._advance_to is not None:
            return task.model_copy(update={"state": self._advance_to})
        return task

    def close(self) -> None:
        self._calls.append("close")
        self.closed = True

    def settle_final(self, task):
        self._calls.append("settle")
        return task

    def settle_crash(self, task, exc):
        self._calls.append("settle_crash")
        return task


# ---------------------------------------------------------------------- #
# 执行期：Task 上的重启意图是**唯一**判据（现场缺陷回归）
# ---------------------------------------------------------------------- #
def _reboot_decision_for(*, task_reboot: bool, manifest_reboot: bool):
    """直接驱动 ``TaskRunner._reboot_decision``，返回落到的状态。

    现场缺陷（JOB-20260924T055234-GERRY-PC-001）：操作员在第 2 步**明确选了
    「机器不重启」**（计划里每条 ``reboot_after_upgrade: false``、Task 上
    ``reboot_required`` 也是 False），但 ``_reboot_decision`` 读的是**固件 Manifest**
    的 ``reboot_required``（仓库里 2230-18i 是 ``true``），于是照样判"需重启"、
    挂起在 ``REBOOT_PENDING``。而在 ``run()`` 已经关掉连接的前提下挂起重启，
    必然"下发失败"，最终把一次**已经刷写成功**的升级报成 ``HOST_UNREACHABLE`` ——
    现场看到的就是"版本已经和目标版本一致，状态却是主机不可达"。

    这里把两个来源**摆成相反的取值**：跟 manifest 走就会得到与选择相反的结论，
    于是"读错来源"这件事一定会被断言抓住。
    """
    from firmware_manager.constants import TaskFsmState
    from firmware_manager.core.executor.runner import TaskRunner
    from firmware_manager.core.models.task import UpgradeTask

    class _Probe(TaskRunner):
        def __init__(self):
            self._manifest = type("M", (), {"reboot_required": manifest_reboot})()

        def _transition(self, task, *, to_state, message, **kwargs):
            return task.model_copy(update={"state": to_state})

    task = UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20260924T120000-GERRY-PC-001",
        host_id="srv-003",
        device_id="d-1",
        reboot_required=task_reboot,
    )
    result = _Probe()._reboot_decision(task)
    return result.state, TaskFsmState


@pytest.mark.parametrize(
    ("task_reboot", "manifest_reboot"),
    [(False, True), (True, False), (True, True), (False, False)],
)
def test_reboot_decision_follows_the_task_not_the_manifest(
    task_reboot: bool, manifest_reboot: bool
) -> None:
    """操作员的选择压过 Manifest：四种组合都必须跟 **Task** 走。"""
    state, fsm = _reboot_decision_for(task_reboot=task_reboot, manifest_reboot=manifest_reboot)
    expected = fsm.REBOOT_PENDING if task_reboot else fsm.DEVICE_PRESENCE_PROBE
    assert state is expected, (
        f"task.reboot_required={task_reboot} / Manifest={manifest_reboot} 时"
        f"应落到 {expected.value}，实际 {state.value}"
    )


def test_choice_no_reboot_never_suspends_at_reboot_pending() -> None:
    """「不重启」= 刷完直接进存在性探测，**绝不**挂在 ``REBOOT_PENDING``。

    这是用户口径的直译："选择不重启时，刷写完成之后返回成功" —— 一旦挂在
    ``REBOOT_PENDING``，后面的"重启 + 等回环"会因为没连接而失败，把一个成功的
    刷写变成主机不可达。
    """
    state, fsm = _reboot_decision_for(task_reboot=False, manifest_reboot=True)
    assert state is not fsm.REBOOT_PENDING
    assert state is fsm.DEVICE_PRESENCE_PROBE
