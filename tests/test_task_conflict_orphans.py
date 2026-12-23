"""``TASK_CONFLICT`` 硬阻断的三条契约：认得准、说得出、解得开。

本文件钉的是 2026-09-29 一次真实现场的**两层**故障。现场症状是同一份库、同一张卡
（srv-003 ``0000:81:00.0``）上每个 Job 都被判 ``TASK_CONFLICT``，而 ``--force`` 绕不过：

**第一层（判据）**：库里两条 09-24 的残 Task 停在 ``WAIT_REBOOT`` / ``REBOOT_PENDING``
且 ``final_state`` 为空，被 :meth:`Repository.conflicting_tasks` 算成"运行中"，
而产品里当时**没有任何入口**能把它们闭环 —— 只能手改 SQLite（绕过 §14 FSM 与 §23 留痕）。

**第二层（真凶，且是第一层修完之后才露出来的）**：``_check_task_conflict`` 根本没能执行。
停用回滚检查时把 ``def`` 整行注释了，却留下两份**活着的** ``@staticmethod``，
装饰器一路落到下一个 ``def`` 上 —— 也就是落到 ``_check_task_conflict`` 头上，
叠成 ``staticmethod(staticmethod(fn))``。于是 ``self._check_task_conflict(...)`` 抛
``TypeError: missing 1 required positional argument: 'self'``，再被 :meth:`PreflightEngine._safe`
收敛成 "TASK_CONFLICT + 执行异常"。**一台设备都没被写过、库里一条残任务都没有，
预检也必然 100% 阻断**，而界面上只写着"本地存在冲突任务"。

三段对应三条契约：

* **认得准**（:class:`~firmware_manager.core.preflight.checks.PreflightEngine` +
  ``conflicting_tasks``）：认卡以物理槽位为锚，名字与序列号都不能当锚点；
* **说得出**（``detail`` 全链路 + 装饰器体检）：结论必须带着"是哪一条残 Task"或
  "这根本不是冲突、是检查自己炸了"，否则现场只能靠下钻数据库破案；
* **解得开**（:mod:`firmware_manager.core.state.orphans`）：残 Task 有产品内出口，
  沿 §14 转移表逐跳收口，绝不裸改 SQL、绝不重发 flash。
"""

from __future__ import annotations

import ast
import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from firmware_manager.constants import (
    DeviceType,
    ErrorCode,
    FinalState,
    JobStatus,
    TaskFsmState,
)
from firmware_manager.core.executor.fsm import TERMINAL_TASK_STATES, assert_transition
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.models.task_event import TaskEvent, TaskEventName
from firmware_manager.core.preflight.checks import (
    PreflightEngine,
    PreflightReport,
    _item_for,
)
from firmware_manager.core.state.orphans import (
    close_orphans,
    converge,
    find_orphans,
)
from firmware_manager.core.state.state_manager import StateManager

pytestmark = pytest.mark.failure_scenario

_HOST_ID = "srv001"
_OTHER_HOST_ID = "srv002"
#: 现场那张卡：一块 HBA 的两个 PCI 功能，**共用同一个序列号**。
_SLOT_A = "0000:81:00.0"
_SLOT_B = "0000:81:00.1"
_SHARED_SERIAL = "P020100300000142"
_PLAN_NAME = "d-0000_81_00_0"
_DISCOVERED_NAME = "d-0000_81_00_0-P020100300000142"

_OLD_JOB_ID = "JOB-20260924T065757-GERRY-PC-001"
_FRESH_JOB_ID = "JOB-20260929T085547-GERRY-PC-001"


# ---------------------------------------------------------------------- #
# 装配辅助：真库 + 真 StateManager，桩掉的只有"外部世界"
# ---------------------------------------------------------------------- #
def _host(host_id: str = _HOST_ID) -> Host:
    return Host(
        id=host_id,
        hostname=host_id,
        address=f"10.0.0.{len(host_id) + 10}",
        port=22,
        username="root",
        enabled=True,
    )


def _device(*, host_id: str = _HOST_ID, pci: str = _SLOT_A, name: str = _PLAN_NAME) -> Device:
    """现场那两张卡：``device_id`` 与 ``serial`` 都得有，才能演出“两套名字 + 共享序列号”。"""
    return Device(
        device_id=name,
        host_id=host_id,
        device_type=DeviceType.HBA,
        vendor="linkdata",
        model="2230-18i",
        pci_address=pci,
        serial=_SHARED_SERIAL,
        firmware_version="0.42",
        adapter="LinkdataHbaAdapter",
    )


def _job(
    job_id: str,
    host_id: str = _HOST_ID,
    *,
    status: JobStatus = JobStatus.PENDING,
    created_at: datetime | None = None,
) -> UpgradeJob:
    return UpgradeJob(
        job_id=job_id,
        name="task-conflict",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=created_at or datetime.now(timezone.utc),
        host_ids=(host_id,),
        status=status,
    )


def _task(
    *,
    job_id: str,
    task_id: str,
    host_id: str = _HOST_ID,
    device_id: str = _PLAN_NAME,
    pci: str = _SLOT_A,
    state: TaskFsmState = TaskFsmState.PREFLIGHT,
    crossed: bool = False,
) -> UpgradeTask:
    return UpgradeTask(
        task_id=task_id,
        job_id=job_id,
        host_id=host_id,
        device_id=device_id,
        pci_address=pci,
        serial=_SHARED_SERIAL,
        state=state,
        flash_boundary_crossed=crossed,
        current_version="0.42",
        original_version="0.42",
        target_version="0.43",
    )


class _Seq:
    """``(task_id, seq)`` 上有唯一约束；测试里手摆时间戳，seq 自己递增即可。"""

    def __init__(self, start: int = 1000) -> None:
        self._next = start

    def plant(
        self,
        repo,
        *,
        task: UpgradeTask,
        when: datetime,
        state: TaskFsmState | None = None,
    ) -> None:
        repo.append_event(
            TaskEvent(
                task_id=task.task_id,
                job_id=task.job_id,
                host_id=task.host_id,
                device_id=task.device_id,
                seq=self._next,
                name=TaskEventName.HEARTBEAT,
                state=state or task.state,
                timestamp=when,
                message="测试植入的活动时间戳",
            )
        )
        self._next += 1


def _seed_residue(
    ctx,
    *,
    job_id: str = _OLD_JOB_ID,
    task_id: str = "TASK-001",
    host_id: str = _HOST_ID,
    device_id: str = _PLAN_NAME,
    pci: str = _SLOT_A,
    state: TaskFsmState = TaskFsmState.WAIT_REBOOT,
    crossed: bool = True,
) -> UpgradeTask:
    """把一条"未闭环残 Task"合法地落进库（host / device / job 都有外键）。"""
    task = _task(
        job_id=job_id,
        task_id=task_id,
        host_id=host_id,
        device_id=device_id,
        pci=pci,
        state=state,
        crossed=crossed,
    )
    ctx.repo.upsert_host(_host(host_id))
    ctx.repo.upsert_devices([_device(host_id=host_id, pci=pci, name=device_id)])
    ctx.repo.save_job(_job(job_id, host_id))
    ctx.repo.save_task(task)
    return task


def _run_conflict_check(ctx, *, host: Host, device, task: UpgradeTask):
    """走**生产链路**跑这一项：``_upgrade_checks`` 里的 lambda + ``_safe`` 的异常收敛。

    刻意不直接调 ``engine._check_task_conflict(...)``：现场的 bug 恰恰长在
    "装饰器把方法变成静态方法、而调用点是 ``self.方法``"这一层，绕开 ``_safe``
    就测不到"异常被伪装成业务错误码"这件事。
    """
    engine = PreflightEngine(settings=ctx.settings, layout=ctx.layout, repository=ctx.repo)
    checks = engine._upgrade_checks(
        host=host,
        device=device,
        task=task,
        entry=None,
        firmware=None,  # type: ignore[arg-type]
    )
    item = next(check for check in checks if check.item.name == "task_conflict")
    return engine._safe(item)


# ---------------------------------------------------------------------- #
# 契约二之半：检查项必须真的在跑，不能把自己炸成"冲突"
# ---------------------------------------------------------------------- #
def test_conflict_check_runs_instead_of_reporting_its_own_crash(ctx, host, device) -> None:
    """**事故钉子**：干净的库上跑这一项，结论必须是"放行"，不是"执行异常"。

    现场翻车时这里返回的是 ``TASK_CONFLICT`` + ``"预检项 task_conflict 执行异常：
    TypeError: ... missing 1 required positional argument: 'self'"``。
    """
    task = _task(job_id=_FRESH_JOB_ID, task_id="TASK-001")

    verdict = _run_conflict_check(ctx, host=host, device=device, task=task)

    assert verdict is None, f"干净的库上不该有冲突，实际：{getattr(verdict, 'error_code', None)}"
    assert device.device_id  # 装配自检：真设备进了真库


def test_task_conflict_is_not_double_decorated() -> None:
    """``@staticmethod`` 不得叠两层，也不得盖在带 ``self`` 的方法上。

    钉的是成因而不是症状：停用一个带装饰器的函数时，只注释 ``def`` 会留下**悬空
    装饰器**，它一路落到下一个 ``def`` 上。这里用运行时的 ``__dict__`` 逐层剥壳，
    所以"落了两层"与"落了一层"都拦得住。
    """
    offenders: list[str] = []
    for name, raw in vars(PreflightEngine).items():
        if not name.startswith("_check"):
            continue
        layers = 0
        func = raw
        while isinstance(func, (staticmethod, classmethod)):
            layers += 1
            func = func.__func__
        if not inspect.isfunction(func):
            continue
        first = next(iter(inspect.signature(func).parameters), "")
        if layers > 1:
            offenders.append(f"{name}: {layers} 层装饰器")
        elif layers == 1 and isinstance(raw, staticmethod) and first == "self":
            offenders.append(f"{name}: @staticmethod 但首参是 self")
    assert not offenders, f"预检方法上出现悬空装饰器：{offenders}"


def test_no_dangling_decorator_in_the_shipped_sources() -> None:
    """源码级同一件事，覆盖面从预检扩到**整个包**。

    运行时体检只能抓到"已经落到某个 ``def`` 上"的那份；``ast`` 看的是装饰器原文，
    于是将来在别的模块（GUI、CLI、adapters）重复同一手口时，第一个报错的是这里。
    """
    root = Path(__file__).resolve().parent.parent
    sources = [*(root / "firmware_manager").rglob("*.py"), *(root / "gui").glob("*.py")]
    offenders: list[str] = []
    for path in sources:
        if "__pycache__" in str(path):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            names = [
                getattr(dec, "id", None) or getattr(dec, "attr", None) or ""
                for dec in node.decorator_list
            ]
            for kind in ("staticmethod", "classmethod"):
                if names.count(kind) > 1:
                    offenders.append(
                        f"{path.name}:{node.lineno} {node.name} 有 {names.count(kind)} 个 @{kind}"
                    )
    assert not offenders, f"装饰器叠层（停用函数时漏注释装饰器）：{offenders}"


# ---------------------------------------------------------------------- #
# 契约一：认卡认的是物理槽位，不是名字、不是序列号
# ---------------------------------------------------------------------- #
def test_residue_is_matched_by_slot_across_both_names(ctx, device) -> None:
    """同一张卡的**两个名字**必须都能认出那条残 Task。

    ``device_id`` 按 ``BDF → serial → board_id`` 派生：计划绑定名是 ``d-0000_81_00_0``，
    实时发现名带序列号后缀。库里存前者、预检手里是后者 —— 只比名字会让阻断"时灵时不灵"。
    """
    _seed_residue(ctx)

    by_plan = ctx.repo.conflicting_tasks([_PLAN_NAME], host_id=_HOST_ID, pci_address=_SLOT_A)
    by_discovered = ctx.repo.conflicting_tasks(
        [_DISCOVERED_NAME], host_id=_HOST_ID, pci_address=_SLOT_A
    )

    assert [item.task_id for item in by_plan] == ["TASK-001"]
    assert [item.task_id for item in by_discovered] == ["TASK-001"], (
        "实时发现名漏掉了冲突：这就是'第一次打开窗口也被阻断'的那一层"
    )


def test_same_bdf_on_another_host_is_not_a_conflict(ctx) -> None:
    """不同服务器上的同一个 BDF 不是同一张卡：``host_id`` 必须参与过滤。"""
    _seed_residue(ctx)

    assert (
        ctx.repo.conflicting_tasks([_PLAN_NAME], host_id=_OTHER_HOST_ID, pci_address=_SLOT_A) == []
    )


def test_shared_serial_does_not_merge_two_slots(ctx) -> None:
    """一块卡的两个 PCI 功能共用序列号，按 serial 认卡会把它们并成一张。

    ``.0`` 上的残 Task 不该永久挡住 ``.1``（那是现场真实存在的两张可独立升级的功能）。
    """
    _seed_residue(ctx)

    hits = ctx.repo.conflicting_tasks(["d-0000_81_00_1"], host_id=_HOST_ID, pci_address=_SLOT_B)

    assert hits == [], f"serial 泄漏进了判据，把 {_SLOT_B} 算成了 {_SLOT_A}：{hits}"


def test_closed_residue_is_not_a_conflict(ctx) -> None:
    """已闭环（``final_state`` 非空）的历史 Task 永不占用设备。"""
    task = _seed_residue(ctx)
    state = StateManager(repo=ctx.repo, settings=ctx.settings)
    state.transition(
        task,
        to_state=TaskFsmState.HOST_UNREACHABLE,
        event_name=TaskEventName.STATE_TRANSITION,
        message="测试：手工收口",
    )

    assert ctx.repo.conflicting_tasks([_PLAN_NAME], host_id=_HOST_ID, pci_address=_SLOT_A) == []


def test_current_task_excludes_itself_but_not_another_job(ctx, host) -> None:
    """自排除按 ``(job_id, task_id)`` 联合：漏了它，每条 Task 都会被自己挡死。

    主循环在进入本检查前已把当前 Task 以 ``PREFLIGHT``（未闭环、属运行态）写库。
    """
    current = _seed_residue(ctx, job_id=_FRESH_JOB_ID, state=TaskFsmState.PREFLIGHT, crossed=False)
    device = _device()

    verdict = _run_conflict_check(ctx, host=host, device=device, task=current)
    assert verdict is None, "当前任务与自己冲突：凡是走到本检查的任务都必然被挡死"

    _seed_residue(ctx, job_id=_OLD_JOB_ID, device_id="d-0000_81_00_1", pci=_SLOT_B)
    same_slot_elsewhere = _seed_residue(ctx, job_id=_OLD_JOB_ID)
    blocked = _run_conflict_check(ctx, host=host, device=device, task=current)
    assert blocked is not None and blocked.error_code is ErrorCode.TASK_CONFLICT
    assert same_slot_elsewhere.task_id in (blocked.message or "")


# ---------------------------------------------------------------------- #
# 契约二：detail 必须一路说到界面/日志上
# ---------------------------------------------------------------------- #
def test_conflict_detail_names_the_culprit_and_the_way_out(ctx, host) -> None:
    """``TASK_CONFLICT`` 只有错误码时，现场等于让人**自己进数据库破案**。"""
    _seed_residue(ctx, state=TaskFsmState.REBOOT_PENDING, crossed=True)
    current = _task(job_id=_FRESH_JOB_ID, task_id="TASK-009")

    verdict = _run_conflict_check(ctx, host=host, device=_device(), task=current)

    assert verdict is not None
    message = verdict.message or ""
    assert _OLD_JOB_ID in message, f"没点出是哪条残 Task 挡的路：{message}"
    assert "TASK-001" in message
    assert "REBOOT_PENDING" in message, "残 Task 的当前状态决定它能怎么闭环，必须写出来"
    assert "已越过 FLASH_BOUNDARY" in message, "越界与否决定收口终态（§14 约束 5），不能省"
    assert "job orphans" in message, "文案承诺的闭环出口必须真的存在（§15.2）"


def test_describe_carries_detail_into_the_log_line(ctx, host) -> None:
    """``report.describe()`` 丢掉 ``detail``，界面就只剩"硬阻断：TASK_CONFLICT"。"""
    _seed_residue(ctx)
    current = _task(job_id=_FRESH_JOB_ID, task_id="TASK-009")
    verdict = _run_conflict_check(ctx, host=host, device=_device(), task=current)
    assert verdict is not None
    item = _item_for("task_conflict", verdict.error_code, detail=verdict.message)
    assert item is not None

    text = PreflightReport(hard_failures=(item,)).describe()

    assert "硬阻断：TASK_CONFLICT" in text
    assert _OLD_JOB_ID in text, f"detail 在渲染时被丢掉：{text}"
    assert not text.endswith("硬阻断：TASK_CONFLICT")


def test_check_exception_is_not_silently_blamed_on_the_database(ctx, host, device) -> None:
    """检查自己炸了仍要**留下炸的证据**。

    ``_safe`` 按 fail-closed 把异常收敛成该项的错误码（刷写工具宁可拦错也不放行），
    但错误码是 ``TASK_CONFLICT`` 而真因是缺陷 —— 现场那次就是靠 detail 里的
    ``TypeError`` 才定位到悬空装饰器。detail 一旦被丢，这条线索就没了。
    """
    engine = PreflightEngine(settings=ctx.settings, layout=ctx.layout, repository=ctx.repo)

    class _Boom:
        item = engine._upgrade_checks(
            host=host,
            device=device,
            task=None,
            entry=None,
            firmware=None,  # type: ignore[arg-type]
        )[0].item

        def run(self):
            raise TypeError("模拟主控缺陷：missing 1 required positional argument: 'self'")

    verdict = engine._safe(_Boom())

    assert verdict is not None and verdict.error_code is _Boom.item.error_code
    assert "执行异常" in (verdict.message or "") and "TypeError" in (verdict.message or "")
    assert "missing 1 required positional argument" in verdict.message


# ---------------------------------------------------------------------- #
# 契约三：残 Task 有产品内出口，且出口沿 FSM
# ---------------------------------------------------------------------- #
def test_find_orphans_ages_by_device_not_by_any_same_named_task(ctx) -> None:
    """``task_id`` 跨 Job 会重复（``TASK-001`` 名下实测 989 条事件、约 50 个 Job）。

    取"最后一条事件"若不带 ``job_id`` + ``device_id``，正主每次预检都在给几天前的
    残迹**续命**：年龄永远算不满阈值，孤儿永远判不出来。这条钉的是那次误判。
    """
    stale = _seed_residue(ctx, job_id=_OLD_JOB_ID)
    fresh = _seed_residue(
        ctx, job_id=_FRESH_JOB_ID, task_id="TASK-001", device_id="d-0000_81_00_1", pci=_SLOT_B
    )
    seq = _Seq()
    now = datetime.now(timezone.utc)
    seq.plant(ctx.repo, task=stale, when=now - timedelta(days=5))
    seq.plant(ctx.repo, task=fresh, when=now - timedelta(minutes=2))

    orphans = find_orphans(ctx.repo, now=now, stale_minutes=60)

    assert [(item.job_id, item.task_id) for item in orphans] == [(_OLD_JOB_ID, "TASK-001")], (
        "新 Job 上同名 Task 的鲜活事件把残迹续命了：事件读取未按设备作用域过滤"
    )
    assert orphans[0].age_minutes >= 60 * 24
    assert orphans[0].touched_device is True, "WAIT_REBOOT + crossed 属已越界（§14 约束 5）"


def test_find_orphans_leaves_fresh_tasks_alone(ctx) -> None:
    """静默未超阈值的 Task **不是**孤儿：判据若用"非终态"，启动扫描会掐掉正在跑的 Task。

    阈值调小则同一条立马变孤儿 —— 两个方向一起钉，才能区分"判据真的是时间窗口"
    与"碰巧把非终态全报了出来"。
    """
    task = _seed_residue(ctx)
    now = datetime.now(timezone.utc)
    _Seq().plant(ctx.repo, task=task, when=now - timedelta(minutes=5))

    assert find_orphans(ctx.repo, now=now, stale_minutes=60) == []
    assert len(find_orphans(ctx.repo, now=now, stale_minutes=1)) == 1


def test_find_orphans_skips_pending_queued_tasks(ctx) -> None:
    """**事故钉子**：排队中的 PENDING 任务不是孤儿，不得被启动扫描/``--apply`` 取消。

    ``max_hosts``（默认 10）限制主机分批执行，第 11 台之后的 Task 会长期停在
    ``PENDING``。它们既没有事件也没有 ``started_at``，最近活动只能一路回落到 Job 的
    ``created_at``；整个 Job 一旦跑过一个静默阈值，这些**还在等调度**的任务就整批
    满足孤儿判据，被收成 ``CANCELLED`` —— 而调度器手里那条 Task 仍在队列里。

    判据必须落在"状态"这一维，而不是"碰巧没有事件"：同一 Job 里再摆一条同样无事件、
    但已开工停在 ``UPLOADING`` 的残迹，扫描必须只报后者。
    """
    created = datetime.now(timezone.utc) - timedelta(hours=2)
    other_device = "d-0000_81_00_1"
    ctx.repo.upsert_host(_host())
    ctx.repo.upsert_devices([_device(), _device(pci=_SLOT_B, name=other_device)])
    ctx.repo.save_job(_job(_OLD_JOB_ID, created_at=created))
    ctx.repo.save_task(_task(job_id=_OLD_JOB_ID, task_id="TASK-001", state=TaskFsmState.PENDING))
    ctx.repo.save_task(
        _task(
            job_id=_OLD_JOB_ID,
            task_id="TASK-002",
            device_id=other_device,
            pci=_SLOT_B,
            state=TaskFsmState.UPLOADING,
        )
    )

    orphans = find_orphans(ctx.repo, now=datetime.now(timezone.utc), stale_minutes=60)

    assert [item.task_id for item in orphans] == ["TASK-002"], (
        "PENDING 排队任务进了孤儿候选：--apply/启动扫描会把仍在等调度的 Task 提前取消"
    )
    assert orphans[0].state is TaskFsmState.UPLOADING, "真残迹必须仍能被报出"


def test_converge_closes_a_post_flash_orphan_honestly(ctx) -> None:
    """已越过 ``FLASH_BOUNDARY`` 的残 Task 只能收"待人工核对"的终态。

    收成 ``SUCCESS`` 是谎报战果，收成 ``ABORTED`` 是假装"没碰过卡"；两者都会让
    现场不再去核对设备真实版本。归因码取 ``REBOOT_TIMEOUT``（等主机回来超时）。
    """
    task = _seed_residue(ctx, state=TaskFsmState.WAIT_REBOOT, crossed=True)
    state = StateManager(repo=ctx.repo, settings=ctx.settings)

    closed = converge(state, task)

    assert closed.state is TaskFsmState.HOST_UNREACHABLE
    assert closed.final_state is FinalState.HOST_UNREACHABLE
    assert closed.error_code is ErrorCode.REBOOT_TIMEOUT
    assert closed.flash_boundary_crossed is True, "收口不得替设备擦掉越界事实"
    assert closed.state not in TERMINAL_TASK_STATES - {TaskFsmState.HOST_UNREACHABLE}
    stored = ctx.repo.get_task_by_device(_OLD_JOB_ID, _PLAN_NAME)
    assert stored is not None and stored.final_state is FinalState.HOST_UNREACHABLE
    # 逐跳合法：收口是沿转移表走的，不是直接 UPDATE 一行 state。
    assert_transition(TaskFsmState.WAIT_REBOOT, TaskFsmState.HOST_UNREACHABLE)


def test_close_orphans_unblocks_the_slot_and_writes_the_job_back(ctx) -> None:
    """闭环出口的最终效果：**下一趟预检不再被这条残 Task 挡住**。

    ``job orphans --apply`` / GUI 启动提示走的都是这一个入口，所以这里钉的是它的
    三条尾约：槽位腾空、Job 聚合态不再挂在"在跑"、留痕写着人工闭环而非某次执行。
    """
    first = _seed_residue(ctx, state=TaskFsmState.WAIT_REBOOT, crossed=True)
    second = _seed_residue(ctx, task_id="TASK-002", device_id="d-0000_81_00_1", pci=_SLOT_B)
    seq = _Seq()
    stale = datetime.now(timezone.utc) - timedelta(days=5)
    seq.plant(ctx.repo, task=first, when=stale)
    seq.plant(ctx.repo, task=second, when=stale)
    assert len(ctx.repo.conflicting_tasks([_PLAN_NAME], host_id=_HOST_ID, pci_address=_SLOT_A)) == 1

    report = close_orphans(
        state=StateManager(repo=ctx.repo, settings=ctx.settings),
        repo=ctx.repo,
        settings=ctx.settings,
        stale_minutes=60,
    )

    assert report.all_closed, report.describe()
    assert report.closed == 2
    assert ctx.repo.conflicting_tasks([_PLAN_NAME], host_id=_HOST_ID, pci_address=_SLOT_A) == []
    assert (
        ctx.repo.conflicting_tasks(["d-0000_81_00_1"], host_id=_HOST_ID, pci_address=_SLOT_B) == []
    )
    assert ctx.repo.get_job(_OLD_JOB_ID).status is JobStatus.FAILED, (
        "全部 Task 已终态而 Job 仍挂在初始态：任务列表里会永远挂着一条僵尸"
    )
    events = ctx.repo.events_of("TASK-001", job_id=_OLD_JOB_ID)
    assert any("人工闭环" in (event.message or "") for event in events), (
        "闭环留痕必须能看出是人工收的，不是某次执行跑出来的（§23）"
    )


def test_close_orphans_can_be_scoped_to_one_job(ctx) -> None:
    """``job_id`` 非空时只动那一个 Job：界面"就这一条碍事"不该顺手全库扫荡。"""
    stale_task = _seed_residue(ctx)
    other_job_task = _seed_residue(
        ctx, job_id=_FRESH_JOB_ID, device_id="d-0000_81_00_1", pci=_SLOT_B
    )
    seq = _Seq()
    stale = datetime.now(timezone.utc) - timedelta(days=5)
    seq.plant(ctx.repo, task=stale_task, when=stale)
    seq.plant(ctx.repo, task=other_job_task, when=stale)

    report = close_orphans(
        state=StateManager(repo=ctx.repo, settings=ctx.settings),
        repo=ctx.repo,
        settings=ctx.settings,
        stale_minutes=60,
        job_id=_OLD_JOB_ID,
    )

    assert [item.orphan.job_id for item in report.results] == [_OLD_JOB_ID]
    assert ctx.repo.get_task_by_device(_FRESH_JOB_ID, "d-0000_81_00_1").final_state is None


# ---------------------------------------------------------------------- #
# 取行的主键：(job_id, task_id) 不唯一时也必须**确定**，不能再抛多结果异常
# ---------------------------------------------------------------------- #
def test_get_task_picks_the_most_recent_start_when_task_id_repeats(ctx) -> None:
    """同一 Job 里两台设备共用 ``TASK-001`` 时，``get_task`` 取 ``started_at`` 最新的一条。

    ``upgrade_tasks`` 真主键是 ``(job_id, device_id)``（§13.2），``task_id`` 只在设备内唯一。
    旧实现抛 ``MultipleResultsFound``，而 ``TaskRunner._settle_crash`` 会因此退回内存态、
    崩溃收口拿不到库里的真实进度；现在口径写死：``started_at`` 最新优先，相同则
    ``device_id`` 升序 —— 同库同参永远同一条（缺陷 2 / P1）。
    """
    older = _seed_residue(ctx)
    newer = _seed_residue(ctx, device_id="d-0000_81_00_1", pci=_SLOT_B)
    now = datetime.now(timezone.utc)
    ctx.repo.save_task(older.model_copy(update={"started_at": now - timedelta(hours=1)}))
    ctx.repo.save_task(newer.model_copy(update={"started_at": now}))

    picked = ctx.repo.get_task(_OLD_JOB_ID, "TASK-001")

    assert picked is not None
    assert picked.device_id == "d-0000_81_00_1", "多行时应取 started_at 最新的那条"
    # 重复调用必须还是同一个结论（确定性，不是"碰运气取到第一行"）。
    assert ctx.repo.get_task(_OLD_JOB_ID, "TASK-001").device_id == picked.device_id
    # 真主键查询不受影响：两台设备各自取回自己那条。
    assert ctx.repo.get_task_by_device(_OLD_JOB_ID, _PLAN_NAME).pci_address == _SLOT_A
    assert ctx.repo.get_task_by_device(_OLD_JOB_ID, "d-0000_81_00_1").pci_address == _SLOT_B


def test_get_task_tie_breaks_by_device_id_when_started_at_is_null(ctx) -> None:
    """两条都没 ``started_at``（早期失败常见）时按 ``device_id`` 升序取 —— 全序、确定。"""
    _seed_residue(ctx)
    _seed_residue(ctx, device_id="d-0000_81_00_1", pci=_SLOT_B)

    picked = {ctx.repo.get_task(_OLD_JOB_ID, "TASK-001").device_id for _ in range(5)}

    assert picked == {_PLAN_NAME}, f"``started_at`` 同为 NULL 时未按 device_id 定序：{picked}"
