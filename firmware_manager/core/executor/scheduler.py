"""并发与分批调度（PRD §16）：**主机并行，主机内按 ``max_devices_per_host`` 控制并行度**。

* ``max_hosts``（默认 10）：最多同时升级 10 台服务器；
* ``max_devices_per_host``（默认 1）：同一主机同一时刻并发操作的硬件设备数。
  默认 1 即“主机内串行”（降低电源风险、PCIe 资源冲突、控制器冲突、重启风险）；
  调大则同主机至多该数量的卡**同批并行**（见 :meth:`TaskScheduler.host_batches`）。
* 主机内顺序严格按 ``order_hint`` 升序，保证**可复现**（§16.2）；
* 高风险（``risk_level=high``）设备排最后；其确认已收敛为**执行前的一次性整体
  确认**，执行中不再逐台暂停征询（批量升级不应被逐台放行打断）；
* Canary 灰度：同主机内设备 Task 无依赖时，单个 Task 失败（含回滚失败）不阻断同主机其他 Task
  （``--keep-going`` 默认）；Adapter 识别到强依赖时可主动阻断后续（``--fail-fast``）。

多主机并行写 ``TaskEvent`` 依赖 SQLite WAL + ``busy_timeout``（§23），避免 ``database is locked``。

**设计要点**

1. :meth:`TaskScheduler.plan_execution_order` 是 §16.2 的**加权排序**实现。权重直接取
   :attr:`UpgradePlanEntry.order_hint`（计划期已算好并落盘），本方法**不再重算**——
   否则计划里的 ``order_hint`` 与执行期实际顺序会漂移，违反"执行严格按其排序，保证可复现"。
   仅做两件事：**过滤出 action=UPGRADE**，以及**高风险设备强制排到最后**（即使其
   ``order_hint`` 更小）。后者是护栏而非排序偏好：高风险设备（承载启动盘的控制器）
   一旦排前面，失败会直接阻断后续所有设备的执行。
2. :meth:`TaskScheduler.host_batches` 返回的是**批次（轮次）**而非主机分组：第 *i* 批
   包含所有主机各自的第 *i* 个 Task。这样"主机并行 + 主机内串行"就等价于"按批次顺序
   执行，批内并行"。批内 Task 必然属于不同主机（同一主机一个 Task 只出现在一批中），
   因此互不冲突。
3. :meth:`TaskScheduler.cancel_at_boundary` 是 §13.1 的实现：``CANCELLED`` 仅在
   **Task 边界**生效。判定依据是 **FSM 出边**而非状态名白名单——只有 ``PENDING``
   能直达 ``CANCELLED``；已越 ``FLASH_BOUNDARY`` 的 Task 处于 ``UPLOADING`` 及之后，
   flash 命令可能已下发，**中断它比跑完它更危险**，故一律不动。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from ...config import Settings
from ...constants import PlanAction, RiskLevel, TaskFsmState
from ...core.models.job import UpgradeJob
from ...core.models.plan import UpgradePlanEntry
from ...core.models.task import UpgradeTask
from ...errors import FwManagerError
from .fsm import TERMINAL_TASK_STATES, can_transition, next_states

__all__ = ["HostConcurrencyPolicy", "TaskScheduler"]

#: 可被 `job cancel` 在边界处取消的源状态。由 FSM 推导，避免手写白名单漂移。
_CANCELLABLE_SOURCES: Final[frozenset[TaskFsmState]] = frozenset(
    state for state in TaskFsmState if can_transition(state, TaskFsmState.CANCELLED)
)


def _pending_by_host_sorted(tasks: list[UpgradeTask]) -> dict[str, list[UpgradeTask]]:
    """终态剔除 + 按主机分桶；桶内按 ``(高风险滞后位, order_hint, device_id)`` 排序。

    :meth:`TaskScheduler.host_batches`（轮次视图）与 :meth:`TaskScheduler.host_queues`
    （流水视图）的公共底座；排序规则与 :meth:`plan_execution_order` 同源，Task 侧
    字段名相同，``order_hint`` 相同时以 ``device_id`` 定序（全序、可复现）。
    """
    pending = [task for task in tasks if task.state is not TaskFsmState.PENDING]
    if pending:
        # 非 PENDING 的 Task 应由上层的断点恢复/重试逻辑单独处理，此处只做防御性剔除。
        tasks = [task for task in tasks if task.state is TaskFsmState.PENDING]

    by_host: dict[str, list[UpgradeTask]] = {}
    for task in tasks:
        by_host.setdefault(task.host_id, []).append(task)

    for host_id, host_tasks in by_host.items():
        by_host[host_id] = sorted(
            host_tasks,
            key=lambda task: (
                1 if task.risk_level is RiskLevel.HIGH else 0,
                task.order_hint,
                task.device_id,
            ),
        )
    return by_host


@dataclass(frozen=True, slots=True)
class HostConcurrencyPolicy:
    """单主机的串行策略。"""

    max_devices_per_host: int
    keep_going: bool

    @property
    def is_serial_per_host(self) -> bool:
        """默认 ``max_devices_per_host=1``，即主机内真正串行。"""
        return self.max_devices_per_host <= 1

    @classmethod
    def from_settings(cls, settings: Settings) -> HostConcurrencyPolicy:
        """由 :class:`~firmware_manager.config.Settings` 构造（``execution`` 段）。"""
        return cls(
            max_devices_per_host=settings.execution.max_devices_per_host,
            keep_going=settings.execution.keep_going,
        )


class TaskScheduler:
    def __init__(self, *, job: UpgradeJob, settings: Settings) -> None:
        self._job = job
        self._settings = settings
        self._policy = HostConcurrencyPolicy.from_settings(settings)

    # ------------------------------------------------------------------ #
    # 公开只读属性
    # ------------------------------------------------------------------ #
    @property
    def policy(self) -> HostConcurrencyPolicy:
        """本 Job 生效的并发策略（§16 默认 max_hosts=10 / max_devices_per_host=1）。"""
        return self._policy

    @property
    def max_hosts(self) -> int:
        """跨主机并行度（§16：默认 10）。"""
        return self._settings.execution.max_hosts

    @property
    def max_devices_per_host(self) -> int:
        return self._policy.max_devices_per_host

    # ------------------------------------------------------------------ #
    # 1. 执行顺序
    # ------------------------------------------------------------------ #
    def plan_execution_order(self, entries: list[UpgradePlanEntry]) -> list[UpgradePlanEntry]:
        """按 ``order_hint`` 升序（§16.2：非启动盘 → 一般数据面 → 启动盘控制器最后；RAID 先于 HBA）。

        **只返回 action=UPGRADE 的条目**：``SKIP`` / ``BLOCK`` / ``NO_MATCH`` /
        ``UNSUPPORTED`` 设备全程不被刷写、不被回滚（§11.3），把它们混进执行队列会让
        "计划条目总数"与"实际执行数"口径不一致，报告侧分不清"没执行"与"执行了但漏记"。

        排序键为 ``(高风险滞后位, order_hint, host_id, device_id)``：

        * ``高风险滞后位``：``risk_level=high`` 记 1（排后），否则 0。§16.2 明确
          "高风险（``high``）设备排最后"，这是**强制护栏**——即使计划给出的
          ``order_hint`` 更小也必须压后，故不能只依赖计划期的权重计算；
        * 后两级键保证**全序**：``order_hint`` 相同时不依赖输入顺序（Python 排序稳定，
          但从数据库读出的顺序不保证），从而"可复现"。

        输入顺序不影响输出；重复条目（同 ``host_id``/``device_id``）会被显式拒绝，
        因为同一设备执行两次等于连续刷两次固件。
        """
        seen: dict[tuple[str, str], UpgradePlanEntry] = {}
        duplicates: list[str] = []
        for entry in entries:
            key = (entry.host_id, entry.device_id)
            if key in seen:
                duplicates.append(f"{entry.host_id}/{entry.device_id}")
            seen[key] = entry
        if duplicates:
            msg = (
                f"计划内同一设备出现多条执行条目，拒绝调度（同一设备连续刷写等于重复下发 flash）："
                f"{sorted(set(duplicates))[:5]}"
            )
            raise FwManagerError(msg)

        executable = [entry for entry in entries if entry.action is PlanAction.UPGRADE]
        return sorted(
            executable,
            key=lambda entry: (
                1 if entry.risk_level is RiskLevel.HIGH else 0,
                entry.order_hint,
                entry.host_id,
                entry.device_id,
            ),
        )

    # ------------------------------------------------------------------ #
    # 2. 分批
    # ------------------------------------------------------------------ #
    def host_batches(self, tasks: list[UpgradeTask]) -> list[list[UpgradeTask]]:
        """把 Task 分批：跨主机并行度 ``max_hosts``；主机内按 ``max_devices_per_host`` 并行。

        返回的是**轮次**列表。每台主机的设备序列（按 §16.2 排序）被切成每
        ``max_devices_per_host`` 个一组，同一组落进同一批，于是同主机至多
        ``max_devices_per_host`` 张卡并行。上层按批推进、批内并发即可同时满足两条策略：

        * 批内主机数受 ``max_hosts`` 约束 → 跨主机并行；
        * 同一主机的设备按每组 ``max_devices_per_host`` 切片 → **主机内并行度由配置决定**；
          默认 ``max_devices_per_host=1`` 时每组只有一个 Task，主机内回到串行（旧行为）。

        每台主机内部按 ``(高风险滞后位, order_hint, device_id)`` 排序（与
        :meth:`plan_execution_order` 同源规则，Task 侧字段名相同）。

        跨主机并行度 ``max_hosts`` 只限制**同时在线的主机数**（一个批内同一主机
        的多个 Task 只占一个主机名额）；主机数多于 ``max_hosts`` 时，多出的主机
        整体排到后面的批次，而不是让同批塞满。

        ⚠️ ``max_devices_per_host > 1`` 会放弃§16.1 的“主机内串行”护栏（同机多卡
        并发 flash 会互相拖垮 IO、且出故障无法归因），只应在确认这些设备
        互不干扰时才调。与 :mod:`firmware_manager.estimates` 的并发模型同源。

        终态 Task（已完成/已取消/已阻断）不参与调度，直接丢弃。
        """
        by_host = _pending_by_host_sorted(tasks)

        # §16.2 顺序优先于并行度：主机按各自"首个 Task"的调度键排定进入队列的次序，
        # 保证低 order_hint 的工作整体先做（尤其启动盘控制器最后）。
        host_order = sorted(
            by_host,
            key=lambda host_id: (
                by_host[host_id][0].order_hint,
                1 if by_host[host_id][0].risk_level is RiskLevel.HIGH else 0,
                host_id,
            ),
        )

        batches: list[list[UpgradeTask]] = []
        concurrency = max(self.max_hosts, 1)
        # 单机并行度：把每台主机的设备序列按 d 个一组切片，同组落进同一批 → 同主机
        # 至多 d 张卡并行。d=1（默认）时切片退化为逐个单元素，行为与“主机内串行”完全一致。
        devices_per_host = max(self.max_devices_per_host, 1)
        for start in range(0, len(host_order), concurrency):
            window = host_order[start : start + concurrency]
            chunks_per_host = {
                host_id: [
                    by_host[host_id][offset : offset + devices_per_host]
                    for offset in range(0, len(by_host[host_id]), devices_per_host)
                ]
                for host_id in window
            }
            depth = max(len(chunks) for chunks in chunks_per_host.values())
            for index in range(depth):
                batch: list[UpgradeTask] = []
                for host_id in window:
                    chunks = chunks_per_host[host_id]
                    if index < len(chunks):
                        batch.extend(chunks[index])
                if batch:
                    batches.append(batch)
        return batches

    def host_queues(self, tasks: list[UpgradeTask]) -> dict[str, list[list[UpgradeTask]]]:
        """主机独立流水视图（执行改造 §3.1）：``{host_id: [任务组, …]}``。

        每台主机一条**串行流水队列**：执行期编排器（
        :meth:`~firmware_manager.core.orchestrator.JobOrchestrator._run_pipelines`）
        为每台主机开一个工作线程按队列消费，同主机 Task 严格按本排序推进
        （单机内串行不变），主机之间各推进各的 —— 旧 :meth:`host_batches`
        "轮次"所隐含的批间硬屏障不再存在。

        组切片规则与 :meth:`host_batches` 完全同源：主机内排序后每
        ``max_devices_per_host`` 个一组（组内并发、组与组之间由流水线程保证先后）。
        队列的**主机次序**也保留 :meth:`host_batches` 的口径（按各自首个 Task 的
        ``order_hint``），让先启动的流水先拿并发名额。

        跨主机并发度不再由批次窗口给出，改由执行期编排器用 ``max_hosts`` 的
        **信号量**限制"同时活跃主机数"（见 :mod:`.pipeline`）——
        排队的主机等的是"某台主机整条流水做完"，而不是"下一轮"。

        终态 Task（已完成/已取消/已阻断）不参与调度，直接丢弃（与
        :meth:`host_batches` 同一防御口径）。
        """
        by_host = _pending_by_host_sorted(tasks)
        devices_per_host = max(self.max_devices_per_host, 1)
        host_order = sorted(
            by_host,
            key=lambda host_id: (
                by_host[host_id][0].order_hint,
                1 if by_host[host_id][0].risk_level is RiskLevel.HIGH else 0,
                host_id,
            ),
        )
        return {
            host_id: [
                by_host[host_id][offset : offset + devices_per_host]
                for offset in range(0, len(by_host[host_id]), devices_per_host)
            ]
            for host_id in host_order
        }

    # ------------------------------------------------------------------ #
    # 3. 边界取消
    # ------------------------------------------------------------------ #
    def cancel_at_boundary(self, tasks: list[UpgradeTask]) -> list[UpgradeTask]:
        """``job cancel``：只取消尚未开始的 Task（Task 边界），进行中的 flash 不可中断（§13.1）。

        返回**应当被置为 CANCELLED 的 Task 列表**（调用方负责实际状态转移），
        不在列表中即保持原状。判定完全由 FSM 出边驱动（:data:`_CANCELLABLE_SOURCES`）：
        当前只有 ``PENDING`` 能直达 ``CANCELLED``。

        刻意**不取消**的状态及理由：

        * ``UPLOADING`` / ``UPLOAD_VERIFY``：虽未越 ``FLASH_BOUNDARY``，
          但传输已开始、设备未被写；中断只会留下半个文件，收益为零而额外引入
          "远端残留"这一状态。让它跑到 ``FLASH_BOUNDARY`` 前的自然检查点即可
          （该点失败走 ``ABORTED``，合法且干净）。
        * ``FLASH_BOUNDARY`` 及之后（含 ``UPGRADING`` / ``ROLLBACK_*``）：
          **flash 命令可能已下发，中断会造成固件半刷**，比跑完更危险（§13.1）。
        * 任何终态：无可取消。
        """
        return [task for task in tasks if task.state in _CANCELLABLE_SOURCES]

    # ------------------------------------------------------------------ #
    # 辅助（供上层编排读取，不含副作用）
    # ------------------------------------------------------------------ #
    def is_terminal(self, task: UpgradeTask) -> bool:
        """Task 是否已到终态（无出边）。"""
        return task.state in TERMINAL_TASK_STATES

    def blocked_successors(
        self, failed: UpgradeTask, tasks: list[UpgradeTask]
    ) -> list[UpgradeTask]:
        """``--fail-fast``：某 Task 失败后同主机后续 Task 应被阻断（§16.3）。

        默认 ``--keep-going``（``policy.keep_going`` 为真）时返回空列表：同主机内
        无依赖的 Task 相互不阻断。Adapter 识别到强依赖时应以 ``--fail-fast`` 运行，
        此时同主机**失败 Task 之后**（按 §16.2 顺序）的 Task 全部阻断。

        "之后"的判据与 :meth:`host_batches` 同源（``order_hint`` → ``device_id``），
        保证阻断集合与执行顺序一致、不出现"跳过中间又执行后面的"。
        """
        if self._policy.keep_going:
            return []
        siblings = sorted(
            (task for task in tasks if task.host_id == failed.host_id and task is not failed),
            key=lambda task: (task.order_hint, task.device_id),
        )
        failed_key = (failed.order_hint, failed.device_id)
        return [
            task
            for task in siblings
            if (task.order_hint, task.device_id) > failed_key and task.state is TaskFsmState.PENDING
        ]

    def describe_failure_path(self, task: UpgradeTask) -> str:
        """§16.1/§16.3 的失败出口提示串，供日志与报告直接引用。"""
        if task.state is TaskFsmState.PENDING:
            return "可在 Task 边界取消（CANCELLED）"
        if task.state is TaskFsmState.CANCELLED:
            return "已取消"
        if task.state in _CANCELLABLE_SOURCES:
            return f"{task.state.value}：可取消"
        if not next_states(task.state):
            return f"{task.state.value}：终态，无后续动作"
        return f"{task.state.value}：已过边界，只能失败出口或继续"
