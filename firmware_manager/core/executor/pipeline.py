"""主机独立流水执行 —— :class:`JobOrchestrator` 的执行驱动核心（3.1 调度改造）。

**改造前（批间硬屏障）**：编排器以"轮次"为单位推进 —— 第 *i* 轮含所有主机的第 *i*
个任务组，**全部主机跑完一轮才进下一轮**，且每轮新建/销毁一个线程池。先完成的主机
要等最慢主机；"慢主机 × 多轮" 的 Job 墙钟 = 最慢主机轮次耗时 × 轮数。

**改造后（主机独立流水）**：把"轮次 × 主机"摊平为**每主机一条串行流水**（队列由
:meth:`TaskScheduler.host_queues` 产出）：每台主机一条工作线程，线程内按
``order_hint`` 顺序逐组推进本机 Task（每组至多 ``max_devices_per_host`` 条同主机
Task，组内并发、组与组之间串行 —— 与旧编排在"单机内"的并发/顺序完全一致）；
主机之间天然并行、互不等待 —— 批间屏障消失，Job 墙钟从
"最慢主机 × 轮数" 回到 "各主机流水耗时取最大"。

跨主机并发度仍受 ``execution.max_hosts`` 约束：以**同时活跃主机数**的信号量给出。
保留它的第一原因是资源口径——SQLite 连接池容量按它推导（见
``database.engine.resolve_pool_sizes``），无上限地放开流水会瞬间吃干连接池，把
执行失败伪装成 "QueuePool limit reached"；语义变化只有一处："排队等下一轮"
变成"排队等有主机整条流水做完"，先完成的主机不再拖住任何一台还在排队的机器。

与旧编排**逐条对齐**的既有语义（缺一不可）：

1. **单机内串行**：主机线程内逐组消费队列，同主机 Task 严格按 ``order_hint`` 顺序
   （高风险滞后位先于 ``order_hint``，与 :meth:`plan_execution_order` 同源）；
2. **``max_devices_per_host``**：组切片规则与旧 :meth:`host_batches` 同源 ——
   同主机同时在跑的任务数不超过该上限（默认 1 即主机内串行）；
3. **取消边界**（§13.1）：``should_stop`` 仍在 **Task 边界**求值（旧实现是轮次边界，
   流水化后是本主机的组边界，只会更及时、不会更晚）；进行中的 Task 自然跑完，
   未开始的按 ``PENDING → CANCELLED`` 收口（原因串与改造前逐字一致）；
4. **fail-fast**：``keep_going=False`` 时"本主机出现过非终态收口 → 挂起该主机、
   后续 Task 在边界取消"的口径原样保持，且**只**影响该主机；
5. **主机级重启**（§16 / 用户口径 2026-10-09）："该主机全部 Task 已收口就立刻在
   后台重启它、互不等待" 不变；流水化后由**本主机自己的线程**在其活跃任务全部闭环时
   触发 —— 重启线程从源头失去"等其它主机"的机会；
6. ``_run_one`` / ``_make_runner`` / ``_notify`` 调用契约不变：Runner 仍由编排器
   装配（测试接缝保留），``notify_lock`` 串行化仍在编排器侧；
7. 主线程等全部主机线程 ``join`` 后照旧走 "重启收口 → 结果并回 → 远端清理 → 返回"
   的 Job 收口路径；线程异常被收集并在 join 之后重新抛出（与旧实现"异常穿出
   ``run()``"一致，不做静默降级）。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from .fsm import TERMINAL_TASK_STATES

if TYPE_CHECKING:
    from ...core.models.task import UpgradeTask
    from .orchestrator import JobOrchestrator

__all__ = ["PipelineRuntime", "run_pipelines"]

#: 取消（§13.1）在 Task 边界收口时写入的审计文案 —— 与改造前"轮次屏障"实现里的
#: 原因串**逐字一致**（现场日志、GUI 事件流都按它检索，改文案等于改对外行为）。
_CANCEL_REASON: Final[str] = "用户在执行期请求取消（Task 边界生效）"
#: fail-fast 挂起（``keep_going=False``）在 Task 边界收口时写入的审计文案，同上。
_FAIL_FAST_REASON: Final[str] = "同主机前置 Task 已失败（--fail-fast），本 Task 在边界取消"

#: 信号量等待的轮询间隔（秒）。排队中的流水必须隔一小段时间重查 ``should_stop``，
#: 否则收到取消后它要等到某台主机整条流水做完才能收口 —— 拖着什么都不做的线程。
_SLOT_POLL_SECONDS: Final[float] = 0.1


def _task_key_of(task: UpgradeTask) -> tuple[str, str]:
    """Job 内唯一键 ``(host_id, device_id)``（定义在编排器，此处延迟导入避免环）。"""
    from ..orchestrator import _task_key

    return _task_key(task)


@dataclass
class PipelineRuntime:
    """一条 Job 的共享流水执行状态（多主机线程只共享这里的可变字段）。

    ``completed`` 由所有主机线程并发写入，``guard`` 保护它：重启的分发判据
    （``host_keys ⊆ completed``）与 ``dict(completed)`` 快照需要一致的视图，
    否则写侧新增键会撞上读侧正在迭代的字典。
    """

    orchestrator: JobOrchestrator
    keep_going: bool
    runner_cls: type
    by_device: dict[str, Any]
    document: Any
    #: 每台主机的**全部** Task（计划原始顺序，含被防御性剔除的非 PENDING 条目）
    #: —— 取消扫描按它逐条收口，与改造前的全量扫描同一口径。
    host_tasks: dict[str, list[UpgradeTask]]
    #: "这台机器是否已全部刷完"的判据集合（见 :meth:`dispatch_ready_reboots`）。
    host_keys: dict[str, set[tuple[str, str]]]
    host_slots: threading.BoundedSemaphore
    reboot_pool: ThreadPoolExecutor
    guard: threading.Lock = field(default_factory=threading.Lock)
    completed: dict[tuple[str, str], UpgradeTask] = field(default_factory=dict)
    parked_hosts: set[str] = field(default_factory=set)
    rebooted_hosts: set[str] = field(default_factory=set)
    reboot_futures: dict[object, str] = field(default_factory=dict)
    #: 主机线程逃逸出的异常（``_run_one`` 本身不该抛，测试替身除外）；
    #: 主线程 join 后取第一条重新抛出，与改造前"异常穿出 run()"一致。
    errors: list[BaseException] = field(default_factory=list)

    # ------------------------------------------------------------------ #
    # 主机线程入口
    # ------------------------------------------------------------------ #
    def run_host(self, host_id: str, chunks: list[list[UpgradeTask]]) -> None:
        """一条主机的独立流水：拿到并发名额后按队列逐组推进，做完释放名额。

        ``_should_stop`` 在**每个组边界**求值（Task 边界取消，§13.1）：组内已在
        跑的 Task 跑完，本机尚未开始的全部在边界一并收口。异常不外抛出线程 ——
        收进 ``errors`` 由主线程 join 后重抛（否则线索会随线程一起消失）。
        """
        acquired = self._acquire_slot()
        try:
            if not acquired:
                self._cancel_remaining(host_id)
            else:
                for chunk in chunks:
                    if self.orchestrator._should_stop():
                        self._cancel_remaining(host_id)
                        break
                    self._run_chunk(host_id, chunk)
            # 本机全部 Task 已收口（含边界取消者）：立刻把自己交给主机级重启，
            # 互不等待其余主机；没有待重启设备时该调用是幂等的空操作。
            self.dispatch_ready_reboots()
        except BaseException as exc:
            # 线程边界必须接住并转交主线程：静默吞掉会让"执行失败"伪装成"无声少结果"。
            self.errors.append(exc)
        finally:
            if acquired:
                self.host_slots.release()

    def _acquire_slot(self) -> bool:
        """排队等一个"活跃主机名额"；排队期间持续响应取消。"""
        should_stop = self.orchestrator._should_stop
        while not should_stop():
            if self.host_slots.acquire(timeout=_SLOT_POLL_SECONDS):
                return True
        return False

    # ------------------------------------------------------------------ #
    # 组执行
    # ------------------------------------------------------------------ #
    def _run_chunk(self, host_id: str, chunk: list[UpgradeTask]) -> None:
        """执行本主机的一个任务组（组内并发 ≤ ``max_devices_per_host``）。

        ``keep_going=False`` 时本机一旦被挂起（前置 Task 非终态收口），从**下一个
        组边界**起逐组把本机 Task 边界取消 —— 与旧实现"在后续轮次的批次起点拦截"
        是同一集合、同一原因串。
        """
        orchestrator = self.orchestrator
        if not self.keep_going and host_id in self.parked_hosts:
            for task in chunk:
                self._settle_cancel(task, reason=_FAIL_FAST_REASON)
            self.dispatch_ready_reboots()
            return
        if len(chunk) == 1:
            self._settle_one(
                orchestrator._run_one(chunk[0], self.runner_cls, self.by_device, self.document),
                host_id,
            )
        else:
            with ThreadPoolExecutor(max_workers=len(chunk)) as pool:
                pending = [
                    pool.submit(
                        orchestrator._run_one,
                        item,
                        self.runner_cls,
                        self.by_device,
                        self.document,
                    )
                    for item in chunk
                ]
                for future in as_completed(pending):
                    self._settle_one(future.result(), host_id)
        # 组收口后再扫一次本机：覆盖"组内最后一个 Task 因 fail-fast 取消"等
        # 未经 :meth:`_settle_one` 触发的情形（与旧实现的批次末尾扫描对位）。
        self.dispatch_ready_reboots()

    def _settle_one(self, task: UpgradeTask, host_id: str) -> None:
        """单 Task 收口：登记 → 挂起本机（非终态）→ 闭环通知 → 重启就绪分发。"""
        with self.guard:
            self.completed[_task_key_of(task)] = task
            if task.state not in TERMINAL_TASK_STATES:
                self.parked_hosts.add(host_id)
        self.orchestrator._notify(task)
        self.dispatch_ready_reboots()

    def _settle_cancel(self, task: UpgradeTask, *, reason: str) -> None:
        """在 Task 边界取消（仅 ``PENDING`` 能直达 ``CANCELLED``）并闭环通知。"""
        from ..orchestrator import _cancel_at_boundary

        cancelled = _cancel_at_boundary(self.orchestrator._ctx, task=task, reason=reason)
        with self.guard:
            self.completed[_task_key_of(cancelled)] = cancelled
        self.orchestrator._notify(cancelled)

    def _cancel_remaining(self, host_id: str) -> None:
        """收口本机**尚未开始**的全部 Task（取消扫描只看本机，与旧实现逐条等价）。"""
        for task in self.host_tasks.get(host_id, ()):
            with self.guard:
                if _task_key_of(task) in self.completed:
                    continue
            self._settle_cancel(task, reason=_CANCEL_REASON)

    # ------------------------------------------------------------------ #
    # 主机级重启
    # ------------------------------------------------------------------ #
    def dispatch_ready_reboots(self) -> None:
        """把"本机全部 Task 已收口"的主机交给后台线程重启（每台一次、互不等待）。

        判据与调用方（编排器的 :meth:`JobOrchestrator._dispatch_ready_reboots`）完全
        一致；这里的差别是触发主体 —— 旧实现只能等主线程在批次边界代扫，现在由
        **本主机自己的流水线程**在活跃任务全部闭环时第一时间触发，
        且全程持有 ``guard``（重启判据要对并发写侧的 ``completed`` 做快照）。
        """
        with self.guard:
            self.orchestrator._dispatch_ready_reboots(
                self.reboot_pool,
                self.reboot_futures,
                self.completed,
                host_keys=self.host_keys,
                rebooted=self.rebooted_hosts,
                by_device=self.by_device,
                document=self.document,
            )


def run_pipelines(
    orchestrator: JobOrchestrator,
    *,
    tasks: list[UpgradeTask],
    queues: dict[str, list[list[UpgradeTask]]],
    keep_going: bool,
    runner_cls: type,
    by_device: dict[str, Any],
    document: Any,
) -> list[UpgradeTask]:
    """驱动"每主机一条流水"，收口后把结果并回计划全集（Job 收口路径不变）。"""
    from ..orchestrator import _MAX_CONCURRENT_HOST_REBOOTS

    host_tasks: dict[str, list[UpgradeTask]] = {host_id: [] for host_id in queues}
    host_keys: dict[str, set[tuple[str, str]]] = {}
    for task in tasks:
        host_tasks.setdefault(task.host_id, []).append(task)
        host_keys.setdefault(task.host_id, set()).add(_task_key_of(task))

    runtime = PipelineRuntime(
        orchestrator=orchestrator,
        keep_going=keep_going,
        runner_cls=runner_cls,
        by_device=by_device,
        document=document,
        host_tasks=host_tasks,
        host_keys=host_keys,
        host_slots=threading.BoundedSemaphore(
            max(orchestrator._ctx.settings.execution.max_hosts, 1)
        ),
        reboot_pool=ThreadPoolExecutor(
            max_workers=max(1, min(len(host_keys), _MAX_CONCURRENT_HOST_REBOOTS))
        ),
    )
    try:
        threads = [
            threading.Thread(
                target=runtime.run_host, name=f"upgrade-{host_id}", args=(host_id, chunks)
            )
            for host_id, chunks in queues.items()
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if runtime.errors:
            raise runtime.errors[0]
        # 流水全部收口后再扫一次：覆盖"主机没有任何流水线程推进路径
        # （空队列 / 全员提前收口）"等没有走到线程内分发的情形。
        runtime.dispatch_ready_reboots()
    finally:
        # ``shutdown(wait=True)``：等所有已提交的主机重启跑完再返回（语义同改造前）。
        runtime.reboot_pool.shutdown(wait=True)

    for future in as_completed(runtime.reboot_futures):
        for key, task in future.result().items():
            runtime.completed[key] = task

    # 收尾善后：删除升级成功的 Task 留在目标机的传送文件（同改造前：全部重启与
    # 逐卡校验收口之后，只删成功的，失败的目录留现场）。
    orchestrator._cleanup_remote_work_dirs(runtime.completed, by_device=by_device, document=document)
    return [runtime.completed.get(_task_key_of(task), task) for task in tasks]
