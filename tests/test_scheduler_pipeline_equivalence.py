"""主机独立流水（§3.1 改造）与旧"批间硬屏障"调度的**语义等价**回归。

改造前的旧编排（已替换）：``TaskScheduler.host_batches`` 产出"轮次"，第 *i* 轮含
**全部**主机各自的第 *i* 个任务组；所有主机跑完一轮才进下一轮，且每轮新建/销毁
一个线程池。先完成的主机要等最慢主机 —— Job 墙钟 = 最慢主机轮次耗时 × 轮数。
改造后：每台主机一条独立流水（:meth:`TaskScheduler.host_queues` +
:mod:`firmware_manager.core.executor.pipeline`），批间屏障消失、主机间互不等待。

本文件用一套**可控耗时的假执行**（覆写 ``orchestrator._run_one``；Task 推进走
**真**的状态机 —— 经 ``ctx.state()`` 按 §14 转移表逐跳落库；主机级重启换成
不留悬念的替身）钉住契约，全程不碰 SSH：

a) 同一条 Task 的状态机轨迹（PENDING → 终态的逐跳状态序列）新旧一致；
b) 同主机任务严格按 ``order_hint`` 轮次顺序执行（高风险滞后位同口径）；
c) 跨主机不再被批间屏障阻塞 —— 快主机不等慢主机，墙钟回到 max(主机耗时)；
d) 取消与 fail-fast 的 Task 边界口径一致：进行中的收尾、未开始的不再开始；
e) ``max_hosts``（测试 settings 为 2）仍限制"同时活跃主机数"。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import pytest

from tests.test_force_passthrough import _context

pytestmark = pytest.mark.failure_scenario

_CANCELLED_BY_USER = "用户在执行期请求取消（Task 边界生效）"
_CANCELLED_BY_FAIL_FAST = "同主机前置 Task 已失败（--fail-fast），本 Task 在边界取消"

_Key = tuple[str, str]


# --------------------------------------------------------------------------- #
# 夹具：剧本（一台设备一条）与执行观察台
# --------------------------------------------------------------------------- #
@dataclass
class _Script:
    """一条 Task 的假执行剧本：走向、耗时与"开跑即回调"。"""

    end: str = "SUCCESS"  # SUCCESS / FAILED_CONNECT / REBOOT_PENDING
    sleep: float = 0.0
    on_start: Callable[[], None] | None = None


@dataclass
class _Journal:
    """执行观察台：状态机轨迹（经 ``ctx.on_transition``）、起止时序、主机活跃度。"""

    _lock: threading.Lock = field(default_factory=threading.Lock)
    trajectories: dict[_Key, list[str]] = field(default_factory=dict)
    starts: list[_Key] = field(default_factory=list)
    start_times: dict[_Key, float] = field(default_factory=dict)
    end_times: dict[_Key, float] = field(default_factory=dict)
    _active_by_host: dict[str, int] = field(default_factory=dict)
    max_concurrent_hosts: int = 0
    reboots: list[str] = field(default_factory=list)

    def record(self, task) -> None:
        """``ctx.on_transition`` 观察点：抓每一个状态转移（含边界取消）。"""
        key = (task.host_id, task.device_id)
        with self._lock:
            sequence = self.trajectories.setdefault(key, [])
            if not sequence:
                sequence.append("PENDING")
            sequence.append(task.state.value)

    def _bump(self, host_id: str, delta: int) -> None:
        self._active_by_host[host_id] = self._active_by_host.get(host_id, 0) + delta
        active = {host for host, n in self._active_by_host.items() if n > 0}
        self.max_concurrent_hosts = max(self.max_concurrent_hosts, len(active))

    def stage_start(self, task) -> None:
        key = (task.host_id, task.device_id)
        with self._lock:
            self.starts.append(key)
            self.start_times[key] = time.monotonic()
            self._bump(task.host_id, +1)

    def stage_end(self, task) -> None:
        key = (task.host_id, task.device_id)
        with self._lock:
            self.end_times[key] = time.monotonic()
            self._bump(task.host_id, -1)


def _flat_keys(spec: dict[str, list[tuple[str, int, str]]]) -> list[_Key]:
    return [
        (host_id, device_id)
        for host_id, entries in spec.items()
        for device_id, _, _ in entries
    ]


def _build_plan(ctx, spec: dict[str, list[tuple[str, int, str]]], *, job_id: str):
    """``{host_id: [(device_id, order_hint, "HIGH"/"MEDIUM")…]}`` → 一个最小 Job。

    Task 全部 PENDING；主机 / 设备与 `_context` 夹具同源，``order_hint`` 与
    ``risk_level`` 取自 spec（"高风险滞后位优先于 order_hint"要被钉住）。
    """
    from firmware_manager.constants import DeviceType, HealthStatus, RiskLevel, TaskFsmState
    from firmware_manager.core.models.device import Device
    from firmware_manager.core.models.host import Host
    from firmware_manager.core.models.job import UpgradeJob
    from firmware_manager.core.models.task import UpgradeTask
    from firmware_manager.core.orchestrator import OrchestrationPlan

    host_ids = list(spec)
    for index, host_id in enumerate(host_ids, start=1):
        ctx.repo.upsert_host(
            Host(id=host_id, hostname=host_id, address=f"10.0.0.{index}", username="root")
        )
    job = UpgradeJob(
        job_id=job_id,
        name="pipeline-equivalence",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=tuple(host_ids),
    )
    ctx.repo.save_job(job)

    devices, tasks = [], []
    for host_no, (host_id, entries) in enumerate(spec.items(), start=1):
        for slot, (device_id, order_hint, risk_name) in enumerate(entries, start=1):
            devices.append(
                Device(
                    device_id=device_id,
                    host_id=host_id,
                    device_type=DeviceType.RAID,
                    vendor="linkdata",
                    model="3260-18i 8G",
                    pci_address=f"0000:{host_no:02d}:00.{slot}",
                    pci_vendor_id="1ff2",
                    pci_device_id="30a2",
                    firmware_version="2.10.0.7",
                    health=HealthStatus.OPTIMAL,
                    adapter="MockAdapter",
                )
            )
            tasks.append(
                UpgradeTask(
                    task_id=f"TASK-{slot:03d}",
                    job_id=job_id,
                    host_id=host_id,
                    device_id=device_id,
                    state=TaskFsmState.PENDING,
                    order_hint=order_hint,
                    risk_level=RiskLevel.HIGH if risk_name == "HIGH" else RiskLevel.MEDIUM,
                )
            )
    ctx.repo.upsert_devices(devices)
    for task in tasks:
        ctx.repo.save_task(task)
    return OrchestrationPlan(document=None, job=job, tasks=tasks, host_map={})


def _stage(ctx, journal: _Journal, scripts: dict[_Key, _Script]):
    """"假 `_run_one` + 假 `_reboot_host`"替身对（真状态机逐跳、零 SSH）。"""
    from firmware_manager.constants import FinalState, TaskFsmState
    from firmware_manager.core.models.task_event import TaskEventName
    from firmware_manager.core.orchestrator import _task_key

    _FULL_LEG: tuple[TaskFsmState, ...] = (
        TaskFsmState.CONNECTING,
        TaskFsmState.DISCOVERING,
        TaskFsmState.MATCHING,
        TaskFsmState.PLAN_GUARD,
        TaskFsmState.PREFLIGHT,
        TaskFsmState.DEVICE_LOCK_ACQUIRE,
        TaskFsmState.BACKUP,
        TaskFsmState.UPLOADING,
        TaskFsmState.UPLOAD_VERIFY,
        TaskFsmState.FLASH_BOUNDARY,
        TaskFsmState.UPGRADING,
        # 需重启闪失效（此计划的 reboot_required=False / 剧本不挂 REBOOT_PENDING）：
        # 成功路径由 REBOOT_DECISION 分流 → 存在性探测 → 校验 → SUCCESS（§14 全链）。
        TaskFsmState.REBOOT_DECISION,
        TaskFsmState.DEVICE_PRESENCE_PROBE,
        TaskFsmState.VERIFYING,
    )

    def _drive(task, end_state: TaskFsmState):
        """沿 §14 转移表逐跳驱动到剧本终态（每跳都过 FSM 校验并落事件）。"""
        state = ctx.state()
        leg = list(_FULL_LEG)
        if end_state is TaskFsmState.FAILED_CONNECT:
            leg = [TaskFsmState.CONNECTING]
        elif end_state is TaskFsmState.REBOOT_PENDING:
            leg = list(_FULL_LEG[:-3])  # 在 UPGRADING 挂起：控制权交回编排层（主机级重启）
        for target in leg:
            task = state.transition(
                task,
                to_state=target,
                event_name=TaskEventName.STATE_TRANSITION,
                message="流水等价用例驱动",
            )
        if task.state is not end_state:
            task = state.transition(
                task,
                to_state=end_state,
                event_name=TaskEventName.STATE_TRANSITION,
                message=f"流水等价用例驱动至 {end_state.value}",
            )
        return task

    def _run_one(task, _runner_cls: Any = None, _by_device: Any = None, _document: Any = None):
        script = scripts[(task.host_id, task.device_id)]
        journal.stage_start(task)
        if script.on_start is not None:
            script.on_start()
        if script.sleep:
            time.sleep(script.sleep)
        result = _drive(task, TaskFsmState[script.end])
        journal.stage_end(task)
        return result

    def _reboot_host(*, host_tasks, **_kwargs):
        # 主机级替身："重启"只推进仍挂起在 REBOOT_PENDING 的那条（被取消/失败者
        # 原样保留——与真 `_reboot_host` 的"重启是主机级动作、只处理挂起者"一致）。
        journal.reboots.append(host_tasks[0].host_id)
        rebooted: dict[_Key, Any] = {}
        for item in host_tasks:
            if item.state is TaskFsmState.REBOOT_PENDING:
                rebooted[_task_key(item)] = item.model_copy(
                    update={"state": TaskFsmState.SUCCESS, "final_state": FinalState.SUCCESS}
                )
            else:
                rebooted[_task_key(item)] = item
        return rebooted

    return _run_one, _reboot_host


# --------------------------------------------------------------------------- #
# a) 轨迹等价
# --------------------------------------------------------------------------- #
def _equivalence_spec() -> dict[str, list[tuple[str, int, str]]]:
    """2×3 双主机、含连接失败与高风险滞后位的混合计划。"""
    return {
        "srv-a": [
            ("d-0000_3b_00_0", 10, "HIGH"),
            ("d-0000_81_00_0", 20, "MEDIUM"),
            ("d-0000_27_00_0", 30, "MEDIUM"),
        ],
        "srv-b": [
            ("d-0000_98_00_0", 10, "MEDIUM"),
            ("d-0000_c8_00_0", 10, "MEDIUM"),
            ("d-0000_c1_00_0", 40, "MEDIUM"),
        ],
    }


def test_trajectories_and_terminals_match_the_serial_reference(tmp_path) -> None:
    """a) 每条 Task 的状态机轨迹与终态：新流水 == 串行参考（复用旧 host_batches）。

    串行参考实现按旧"批间硬屏障"调度**逐批串行**驱动整个 Job —— 那是每一条 Task
    在旧调度下一定会得到的推进序列。新流水必须给出同一序列、同一终态。
    （重启路径的独立性由 ``test_reboot_parallel`` 钉住，本用例的 REBOOT_PENDING
    语义在 d-2 里单独处理。）
    """
    from firmware_manager.constants import TaskFsmState
    from firmware_manager.core.executor.scheduler import TaskScheduler
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    spec = _equivalence_spec()
    reference_plan = _build_plan(ctx, spec, job_id="JOB-20261029T000001-GERRY-PC-001")
    pipeline_plan = _build_plan(ctx, spec, job_id="JOB-20261029T000002-GERRY-PC-001")

    scripts = {key: _Script() for key in _flat_keys(spec)}
    scripts[("srv-a", "d-0000_3b_00_0")].end = "FAILED_CONNECT"  # 高风险卡连不上

    reference = _Journal()
    reference_run, _ = _stage(ctx, reference, scripts)
    ctx.on_transition = reference.record
    try:
        scheduler = TaskScheduler(job=reference_plan.job, settings=ctx.settings)
        for batch in scheduler.host_batches(reference_plan.tasks):
            for task in batch:
                reference_run(task)
    finally:
        ctx.on_transition = None

    pipeline = _Journal()
    pipeline_run, pipeline_reboot = _stage(ctx, pipeline, scripts)
    orchestrator = JobOrchestrator(
        ctx, plan=pipeline_plan, on_state_change=pipeline.record
    )
    orchestrator._run_one = pipeline_run  # type: ignore[method-assign]
    orchestrator._reboot_host = pipeline_reboot  # type: ignore[method-assign]
    results = orchestrator.run(keep_going=True)

    by_key = {(task.host_id, task.device_id): task for task in results}
    assert len(by_key) == len(pipeline_plan.tasks) == 6, by_key
    for key, task in by_key.items():
        expected = reference.trajectories[key]
        assert pipeline.trajectories[key] == expected, (
            f"{key} 的状态机轨迹与串行参考不一致：{pipeline.trajectories[key]} != {expected}"
        )
        ending = (
            TaskFsmState.FAILED_CONNECT
            if key == ("srv-a", "d-0000_3b_00_0")
            else TaskFsmState.SUCCESS
        )
        assert task.state is ending, f"{key} 终态不符：{task.state} != {ending}"
        assert task.final_state is not None, f"{key} 必须落最终业务态"


# --------------------------------------------------------------------------- #
# b) 单机内顺序
# --------------------------------------------------------------------------- #
def test_same_host_tasks_run_strictly_in_order_hint_order(tmp_path) -> None:
    """b) 单机内串行：同主机 Task 按 order_hint 轮次顺序执行，高风险滞后位同口径。"""
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    spec: dict[str, list[tuple[str, int, str]]] = {
        "srv-a": [
            ("d-0000_27_00_0", 30, "MEDIUM"),
            ("d-0000_81_00_0", 10, "MEDIUM"),
            ("d-0000_3b_00_0", 5, "HIGH"),
            ("d-0000_38_00_0", 20, "MEDIUM"),
        ]
    }
    plan = _build_plan(ctx, spec, job_id="JOB-20261029T000003-GERRY-PC-001")
    journal = _Journal()
    scripts = {key: _Script(sleep=0.01) for key in _flat_keys(spec)}
    host_worker, reboot = _stage(ctx, journal, scripts)
    orchestrator = JobOrchestrator(ctx, plan=plan, on_state_change=journal.record)
    orchestrator._run_one = host_worker  # type: ignore[method-assign]
    orchestrator._reboot_host = reboot  # type: ignore[method-assign]

    orchestrator.run(keep_going=True)

    executed = [key for key in journal.starts if key[0] == "srv-a"]
    assert executed == [
        ("srv-a", "d-0000_81_00_0"),  # hint 10
        ("srv-a", "d-0000_38_00_0"),  # hint 20
        ("srv-a", "d-0000_27_00_0"),  # hint 30
        ("srv-a", "d-0000_3b_00_0"),  # HIGH：即使 hint=5 也强制殿后
    ], f"同主机执行序必须按 (高风险滞后位, order_hint)：{executed}"


# --------------------------------------------------------------------------- #
# c) 跨主机不被屏障阻塞
# --------------------------------------------------------------------------- #
def test_fast_host_does_not_wait_for_slow_host_across_rounds(tmp_path) -> None:
    """c) 快主机不等慢主机：旧批间屏障彻底消失（墙钟从"轮次串加"回到 max）。

    srv-a 一条任务 1.8s（旧调度里它只占"第 0 轮"）；srv-b 两条：首条 0.08s、
    次条 2.0s。旧批次把 srv-b 次条压进"第 1 轮"——要等 srv-a 的第 0 轮
    （1.8s）结束才开工；新流水下 srv-b 次条在本机首条收尾（≈0.1s）后立刻开工。
    四个 sleep 整体放大约 4×：CI 慢机上线程调度抖动实测可达 ~0.5s，若设计差异只有
    0.4s 会被抖动淹没（2026-11-19 py3.10 下限探测偶发红）；放大后差异 ~1.7s 远大于
    抖动，两个判据（开工时刻 + 墙钟）都能稳定区分"有屏障 / 无屏障"。
    """
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    spec: dict[str, list[tuple[str, int, str]]] = {
        "srv-a": [("d-0000_81_00_0", 10, "MEDIUM")],
        "srv-b": [("d-0000_98_00_0", 10, "MEDIUM"), ("d-0000_c8_00_0", 20, "MEDIUM")],
    }
    plan = _build_plan(ctx, spec, job_id="JOB-20261029T000004-GERRY-PC-001")
    journal = _Journal()
    # gstack-timing-ok: 放大 4× 让设计差异远大于 CI 调度抖动（实测可达 ~0.5s）
    slow, fast, heavy = 1.8, 0.08, 2.0
    scripts = {
        ("srv-a", "d-0000_81_00_0"): _Script(sleep=slow),
        ("srv-b", "d-0000_98_00_0"): _Script(sleep=fast),
        ("srv-b", "d-0000_c8_00_0"): _Script(sleep=heavy),
    }
    host_worker, reboot = _stage(ctx, journal, scripts)
    orchestrator = JobOrchestrator(ctx, plan=plan, on_state_change=journal.record)
    orchestrator._run_one = host_worker  # type: ignore[method-assign]
    orchestrator._reboot_host = reboot  # type: ignore[method-assign]

    started = time.monotonic()
    results = orchestrator.run(keep_going=True)
    elapsed = time.monotonic() - started
    assert all(task.final_state is not None for task in results), results

    slow_a_done = next(t for (host, _), t in journal.end_times.items() if host == "srv-a")
    b_first_start = journal.start_times[("srv-b", "d-0000_98_00_0")]
    heavy_b_start = journal.start_times[("srv-b", "d-0000_c8_00_0")]
    # 判据 1：srv-b 次条的开工时刻必须落在 srv-a 首条收尾**之前**相当深的位置
    # （以 srv-b 首条开工为基准 —— 相对量，免得比较器带进进程级绝对钟偏差）。
    # 旧批次门槛 ≈ slow(1.8s)；新流水门槛 ≈ fast + 调度抖动(≈0.1~0.6s)。
    # 取 slow*0.6=1.08s：远高于新流水抖动，又远低于旧批次的 1.8s，能稳定区分。
    assert heavy_b_start - b_first_start < slow * 0.6, (
        f"srv-b 次条（开工于首条后 {heavy_b_start - b_first_start:.3f}s）"
        f"等到了 srv-a 收尾（{slow_a_done:.3f}s 绝对钟）附近才开工——批间硬屏障回来了"
    )
    # 判据 2：墙钟量级是 max(主机耗时)，不是"慢主机 + 快主机逐轮相加"。
    # 旧调度 ≈ slow + heavy + fast ≈ 3.88s；新流水 ≈ max(slow, fast+heavy)+ε ≈ 2.08s。
    # 余量按"能区分 sum 与 max、又能容纳线程调度抖动"来定：sum 与 max 之间有
    # ~1.8s 的鸿沟，取 max*1.5+0.15s（≈3.27s）仍远低于 sum(3.88s)，足以容纳抖动。
    ceiling = max(slow, fast + heavy) * 1.5 + 0.15
    # gstack-timing-ok: 断言的是调度语义（墙钟为 max 而非 sum），阈值只作量级捕获，留足调度抖动余量
    assert elapsed < ceiling, (
        f"墙钟 {elapsed:.2f}s > {ceiling:.2f}s：快主机仍被慢主机的轮次牵着走（sum 而非 max）"
    )


# --------------------------------------------------------------------------- #
# d) 取消边界
# --------------------------------------------------------------------------- #
def test_cancel_boundaries_finish_inflight_tasks_and_drop_rest(tmp_path) -> None:
    """d-1) 中途取消：进行中的收尾（完整轨迹），未开始的不再开始（PENDING→CANCELLED）。

    取消标记（``should_stop`` / GUI 的取消按钮）在 A、B 两台各自首条任务都开跑
    **之后**触发；srv-a 的长任务照常收尾，srv-b 的第二条在本机下一个组边界
    被取消 —— 未跑过的任务只会得到这一个去向。
    """
    from firmware_manager.constants import TaskFsmState
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    flip = threading.Event()
    arrived: set[str] = set()
    lock = threading.Lock()

    def _arrive(name: str) -> None:
        with lock:
            arrived.add(name)
        if len(arrived) == 2:  # 两台都开跑后取消才"到达"：时刻之前的都在边界内仍未开始
            flip.set()

    spec: dict[str, list[tuple[str, int, str]]] = {
        "srv-a": [("d-0000_81_00_0", 10, "MEDIUM")],
        "srv-b": [("d-0000_98_00_0", 10, "MEDIUM"), ("d-0000_c8_00_0", 20, "MEDIUM")],
    }
    plan = _build_plan(ctx, spec, job_id="JOB-20261029T000005-GERRY-PC-001")
    journal = _Journal()
    scripts = {
        ("srv-a", "d-0000_81_00_0"): _Script(
            sleep=0.30, on_start=lambda: _arrive("a")
        ),
        ("srv-b", "d-0000_98_00_0"): _Script(
            sleep=0.05, on_start=lambda: _arrive("b")
        ),
        ("srv-b", "d-0000_c8_00_0"): _Script(),
    }
    host_worker, reboot = _stage(ctx, journal, scripts)
    orchestrator = JobOrchestrator(
        ctx, plan=plan, on_state_change=journal.record, should_stop=flip.is_set
    )
    orchestrator._run_one = host_worker  # type: ignore[method-assign]
    orchestrator._reboot_host = reboot  # type: ignore[method-assign]

    results = orchestrator.run(keep_going=True)
    by_key = {(task.host_id, task.device_id): task for task in results}

    assert by_key[("srv-a", "d-0000_81_00_0")].state is TaskFsmState.SUCCESS, by_key
    assert by_key[("srv-b", "d-0000_98_00_0")].state is TaskFsmState.SUCCESS, by_key
    dropped = by_key[("srv-b", "d-0000_c8_00_0")]
    assert dropped.state is TaskFsmState.CANCELLED, by_key
    assert dropped.error_message == _CANCELLED_BY_USER
    assert journal.trajectories.get(("srv-b", "d-0000_c8_00_0")) == ["PENDING", "CANCELLED"]
    assert ("srv-b", "d-0000_c8_00_0") not in journal.starts, (
        "被取消的任务不得真正进入执行"
    )


def test_fail_fast_parks_only_the_own_host(tmp_path) -> None:
    """d-2) fail-fast：挂起仅影响本机；其它主机照常；重启分发照旧（本机自行触发）。

    srv-a 首条收在 REBOOT_PENDING（非终态挂起）→ keep_going=False 时该机后续
    Task 在边界取消（原因串与旧编排逐字一致）；srv-b 无恙。主机级重启在"该机
    全部 Task 已收口（含被取消者）"后由**本机自己的流水**线程触发。
    """
    from firmware_manager.constants import TaskFsmState
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    spec: dict[str, list[tuple[str, int, str]]] = {
        "srv-a": [
            ("d-0000_81_00_0", 10, "MEDIUM"),
            ("d-0000_27_00_0", 20, "MEDIUM"),
            ("d-0000_38_00_0", 30, "MEDIUM"),
        ],
        "srv-b": [("d-0000_98_00_0", 10, "MEDIUM")],
    }
    plan = _build_plan(ctx, spec, job_id="JOB-20261029T000006-GERRY-PC-001")
    journal = _Journal()
    scripts = {key: _Script() for key in _flat_keys(spec)}
    scripts[("srv-a", "d-0000_81_00_0")].end = "REBOOT_PENDING"
    host_worker, reboot = _stage(ctx, journal, scripts)
    orchestrator = JobOrchestrator(ctx, plan=plan, on_state_change=journal.record)
    orchestrator._run_one = host_worker  # type: ignore[method-assign]
    orchestrator._reboot_host = reboot  # type: ignore[method-assign]

    results = orchestrator.run(keep_going=False)
    by_key = {(task.host_id, task.device_id): task for task in results}

    assert by_key[("srv-a", "d-0000_81_00_0")].state is TaskFsmState.SUCCESS, by_key
    assert by_key[("srv-b", "d-0000_98_00_0")].state is TaskFsmState.SUCCESS, (
        f"fail-fast 只挂起本机，不能牵连其它主机：{by_key}"
    )
    for device in ("d-0000_27_00_0", "d-0000_38_00_0"):
        parked_task = by_key[("srv-a", device)]
        assert parked_task.state is TaskFsmState.CANCELLED, by_key
        assert parked_task.error_message == _CANCELLED_BY_FAIL_FAST
        assert journal.trajectories[("srv-a", device)] == ["PENDING", "CANCELLED"]
    assert journal.reboots == ["srv-a"], f"主机级重启应分发给 srv-a：{journal.reboots}"


# --------------------------------------------------------------------------- #
# e) max_hosts 上限
# --------------------------------------------------------------------------- #
def test_max_hosts_still_bounds_concurrent_active_hosts(tmp_path) -> None:
    """e) ``max_hosts``（测试 settings 为 2）仍是"同时活跃主机数"的上限。"""
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    spec: dict[str, list[tuple[str, int, str]]] = {
        "srv-a": [("d-0000_81_00_0", 10, "MEDIUM")],
        "srv-b": [("d-0000_98_00_0", 10, "MEDIUM")],
        "srv-c": [("d-0000_c1_00_0", 10, "MEDIUM")],
    }
    plan = _build_plan(ctx, spec, job_id="JOB-20261029T000007-GERRY-PC-001")
    journal = _Journal()
    scripts = {key: _Script(sleep=0.06) for key in _flat_keys(spec)}
    host_worker, reboot = _stage(ctx, journal, scripts)
    orchestrator = JobOrchestrator(ctx, plan=plan, on_state_change=journal.record)
    orchestrator._run_one = host_worker  # type: ignore[method-assign]
    orchestrator._reboot_host = reboot  # type: ignore[method-assign]

    results = orchestrator.run(keep_going=True)

    assert all(task.final_state is not None for task in results), results
    assert journal.max_concurrent_hosts <= ctx.settings.execution.max_hosts, (
        "同时活跃主机数超出 max_hosts（信号量没生效）"
    )
