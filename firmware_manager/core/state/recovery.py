"""``RecoveryScan`` —— 主控崩溃后的断点恢复（PRD §15.1）——硬约束 10。

固件刷写过程主控崩溃，**不能依赖内存状态**：

1. State Manager 已持久化关键事件点；
2. 平台重启执行 **Recovery Scan**：SSH 重连，重新 Discovery 读取硬件**真实**固件版本；
3. 结合数据库持久态 + 当前硬件真实状态重新判定走向；**禁止直接继续内存中的旧任务**；
4. **"命令已发、结果未知"**（``UPGRADE_COMMAND_SENT`` 但未 ``UPGRADE_FINISHED``）：

   * 版本已变更至目标值 → 判 ``SUCCESS``；
   * 版本未变 → 据设备是否处于中间态 / 激活待重启，决定**补发激活命令**或**转入回滚链路**；
   * 判定设整体超时兜底，超时标记需人工介入，禁止无限等待；

5. **与设备锁配合**（§16.1）：Recovery Scan 前须先清理 / 接管本主控在目标机上的陈旧锁
   （TTL 已过期即可安全抢占），否则崩溃后重启会被自己的锁挡住。
"""

from __future__ import annotations

import shlex
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING

from ...config import Settings
from ...constants import COMPONENT_LABELS, DEVICE_LOCK_TTL_SECONDS, POST_FLASH_STATES, Component
from ...core.models.device import Device
from ...core.models.job import UpgradeJob
from ...core.models.task import UpgradeTask
from ...core.models.task_event import TaskEventName
from ...core.state.state_manager import StateManager
from ...errors import FwManagerError
from ...identity import match_by_identity
from ...versioning import version_equal

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ...adapters.base import DeviceAdapter
    from ...core.models.host import Host
    from ...database.repository import Repository
    from ...paths import Layout
    from ...transport.executor import RemoteExecutor

__all__ = [
    "RecoveryAction",
    "RecoveryPlan",
    "RecoveryRunner",
    "RecoveryScan",
    "RecoveryState",
]


class RecoveryAction(str, Enum):
    MARK_SUCCESS = "MARK_SUCCESS"  # 真实版本已达目标 → 判成功
    RESUME_ACTIVATE = "RESUME_ACTIVATE"  # 已刷未激活 → 补发激活命令
    # 回滚功能已停用（2026-09-29）：原 ``ENTER_ROLLBACK``（版本未变且已越过
    # FLASH_BOUNDARY → 进回滚链路）已取消，该情形一律转 ``NEED_MANUAL``。
    # ENTER_ROLLBACK = "ENTER_ROLLBACK"
    MARK_ABORTED = "MARK_ABORTED"  # 未越过 FLASH_BOUNDARY → 设备未被触碰（约束 5）
    NEED_MANUAL = "NEED_MANUAL"  # 判定超时 / 无法确定 → 人工介入


class RecoveryState(str, Enum):
    """**崩溃时** Task 的可恢复性分类（由持久化事件流推导，与内存无关）。"""

    NOT_STARTED = "NOT_STARTED"  # 无 UPGRADE_STARTED：尚未触碰设备
    COMMAND_UNKNOWN = (
        "COMMAND_UNKNOWN"  # UPGRADE_COMMAND_SENT 但无 UPGRADE_FINISHED（§15.1 第 4 条）
    )
    COMMAND_FINISHED = "COMMAND_FINISHED"  # 命令已返回（成败未知，取决于返回码与实测版本）
    UNRECOVERABLE = "UNRECOVERABLE"  # 无法从事件流判定（事件缺失/矛盾）


@dataclass(frozen=True, slots=True)
class _ComponentVersion:
    """一个组件的恢复判定输入（实测 / 目标 / 原版本）。"""

    component: Component
    observed: str | None
    target: str | None
    original: str | None

    @property
    def label(self) -> str:
        return COMPONENT_LABELS.get(self.component, self.component.value)


def _versions_text(checks: Sequence[_ComponentVersion], attr: str) -> str | None:
    """把逐组件的某个版本字段渲染成一句能直接进日志 / 报告的话。

    **单组件原样返回那个值（``None`` 也原样）**：既有日志与用例读的就是
    ``实测版本 2.10.0.7 已达目标 V10`` 这种老格式，加组件前缀等于无谓地改口径；
    多组件才带上组件名 —— 否则"V10"到底是谁的版本看不出来，而恢复判定最怕的
    就是拿一个组件的读数去替另一个组件作证。
    """
    if len(checks) == 1:
        return getattr(checks[0], attr)
    if not checks:
        return None
    return "、".join(f"{item.label} {getattr(item, attr) or '未知'}" for item in checks)


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    """一个 Task 的恢复判定结论（附判定依据，供报告"一跳信息"）。"""

    task_id: str
    action: RecoveryAction
    observed_version: str | None
    reason: str = ""

    @property
    def needs_manual(self) -> bool:
        return self.action is RecoveryAction.NEED_MANUAL


@dataclass(frozen=True, slots=True)
class RecoveryScan:
    """整 Job 的恢复扫描结果。"""

    job_id: str
    plans: tuple[RecoveryPlan, ...] = ()
    stale_locks_taken: tuple[str, ...] = ()

    def needs_manual(self) -> list[RecoveryPlan]:
        return [plan for plan in self.plans if plan.action is RecoveryAction.NEED_MANUAL]

    def by_action(self, action: RecoveryAction) -> list[RecoveryPlan]:
        return [plan for plan in self.plans if plan.action is action]

    def summary(self) -> str:
        """一行摘要，供 ``job show`` / 报告直接引用。"""
        counts = {action: len(self.by_action(action)) for action in RecoveryAction}
        parts = [f"{action.value}={count}" for action, count in counts.items() if count]
        taken = f" 接管陈旧锁={len(self.stale_locks_taken)}" if self.stale_locks_taken else ""
        return f"恢复扫描 {self.job_id}：共 {len(self.plans)} 个 Task（{'，'.join(parts) or '无'}）{taken}"


class RecoveryRunner:
    def __init__(
        self,
        *,
        state: StateManager,
        settings: Settings,
        repo: Repository | None = None,
        layout: Layout | None = None,
        executor_factory: Callable[[Host], RemoteExecutor] | None = None,
        adapter_factory: Callable[[Host, str], DeviceAdapter] | None = None,
        inventory: Sequence[Host] = (),
        console_host: str | None = None,
    ) -> None:
        self._state = state
        self._settings = settings
        self._repo = repo
        self._layout = layout
        self._executor_factory = executor_factory
        self._adapter_factory = adapter_factory
        #: Host 凭据不入库，恢复扫描须由调用方注入 Inventory（§7）。
        self._inventory: tuple[Host, ...] = tuple(inventory)
        #: 本主控主机名（用于识别"自己遗留的锁"）。默认取系统 hostname。
        self._console_host = console_host or socket.gethostname()

    # ------------------------------------------------------------------ #
    # 1. 崩溃现场分类（纯事件流，不依赖内存）
    # ------------------------------------------------------------------ #
    def classify(self, task: UpgradeTask) -> RecoveryState:
        """由**持久化事件流**判定崩溃时 Task 处于哪个可恢复类别（§15.1 第 1/3 条）。

        只读事件流，不看 ``task.state``：内存中的状态正是崩溃丢掉的东西，
        而 ``Task.state`` 字段虽然也落库了，但它的语义是"最后写入的意图"，
        与"命令是否真的发出去了"（``UPGRADE_COMMAND_SENT``）可能不一致——
        §15.1 第 4 条明确要求以**事件点**为判据。

        ``UNRECOVERABLE`` 只在事件流自相矛盾时返回（例如有 ``UPGRADE_FINISHED``
        却无 ``UPGRADE_COMMAND_SENT``），这种数据缺陷必须交人工，不得猜测。
        """
        if self._repo is None:
            msg = "RecoveryRunner 未注入 Repository，无法读取事件流（§15.1 第 1 条）"
            raise FwManagerError(msg)
        events = self._repo.events_of(task.task_id)
        names = {event.name for event in events}
        has_started = TaskEventName.UPGRADE_STARTED in names
        has_sent = TaskEventName.UPGRADE_COMMAND_SENT in names
        has_finished = TaskEventName.UPGRADE_FINISHED in names
        has_rollback_started = TaskEventName.ROLLBACK_STARTED in names
        has_rollback_finished = TaskEventName.ROLLBACK_FINISHED in names

        if has_rollback_finished and not has_rollback_started:
            return RecoveryState.UNRECOVERABLE
        if has_finished and not has_sent:
            return RecoveryState.UNRECOVERABLE
        if not has_started:
            # 未 UPGRADE_STARTED：flash 绝无可能下发（flash 只在越过 FLASH_BOUNDARY 后被提交）
            return RecoveryState.NOT_STARTED
        if has_sent and not has_finished:
            return RecoveryState.COMMAND_UNKNOWN
        return RecoveryState.COMMAND_FINISHED

    # ------------------------------------------------------------------ #
    # 2. 扫描
    # ------------------------------------------------------------------ #
    def scan(self, job: UpgradeJob, *, deadline_seconds: float | None = None) -> RecoveryScan:
        """重连 + 重 Discovery + 逐 Task 判定（**整体超时兜底**）。

        流程严格按 §15.1：

        1. **先接管陈旧锁**（第 5 条）——否则崩溃后重启会被自己留在目标机上的锁挡住。
           这一步必须在读硬件状态之前做：抢占失败说明锁仍在有效心跳内，
           意味着另一个主控/进程正在操作该设备，此时任何重 Discovery 结论都不可信。
        2. 逐个未闭环 Task 重新 Discovery 读**真实**版本，再走 :meth:`decide` 判定。
        3. **禁止直接继续内存中的旧任务**：本方法只产出 :class:`RecoveryPlan`，
           由调用方（CLI ``job recover``）按 plan 显式驱动状态机。

        ``deadline_seconds`` 是**本次判定的整体预算**（§15.1 第 4 条“判定设整体超时兜底”）：
        超时后不再重 Discovery（连不上的主机会把扫描拖成以小时计），余下 Task 一律
        直接出 ``NEED_MANUAL``，但仍**逐个出结论** —— 报告里缺行比“结论是需人工”更危险。
        传入 ``None``（默认）表示不限时；CLI ``job recover --timeout`` 负责给值。

        ``stale_locks_taken`` 记录本次抢占的锁路径；抢占事件由
        :meth:`reclaim_stale_locks` 落 ``LOCK_STOLEN`` 事件留痕。
        """
        if self._repo is None:
            msg = "RecoveryRunner 未注入 Repository，无法执行恢复扫描"
            raise FwManagerError(msg)

        taken = self.reclaim_stale_locks(job)
        # 零预算 = 没有时间可用，必须无条件判超时：不能靠 ``now > deadline``——
        # 粗精度单调钟上 ``deadline = now``，同一次 tick 内比较为假会误进 Discovery
        # （2026-11-19 py3.10 CI 偶发红）。负数预算同样按耗尽处理（``max(., 0)`` 后为 0）。
        budget_exhausted = deadline_seconds is not None and deadline_seconds <= 0
        deadline = (
            None if deadline_seconds is None else time.monotonic() + max(deadline_seconds, 0.0)
        )

        def expired() -> bool:
            return budget_exhausted or (
                deadline is not None and time.monotonic() > deadline
            )

        plans: list[RecoveryPlan] = []
        for task in self._repo.tasks_of_job(job.job_id):
            if task.final_state is not None:
                continue  # 已闭环，无需恢复
            if expired():
                plans.append(self.decide(task, live_device=None, deadline_reached=True))
                continue
            try:
                live = self._rediscover(job, task)
            except Exception:
                # §15.1 第 3 条要求"逐个出结论"：报告里**缺一行**比"结论是需人工"危险得多 ——
                # 少一行就没人知道那个 Task 还没闭环。故这里收成 NEED_MANUAL。
                live = None
            plans.append(
                self.decide(
                    task,
                    live_device=live,
                    deadline_reached=expired(),
                )
            )
        return RecoveryScan(job_id=job.job_id, plans=tuple(plans), stale_locks_taken=taken)

    def reclaim_stale_locks(self, job: UpgradeJob) -> tuple[str, ...]:
        """接管 / 清理本主控在目标机上遗留的陈旧设备锁（§15.1 第 5 条）。

        **只抢"本主控自己"的锁**：锁目录里的 ``owner.meta`` 记录着主控 hostname。
        抢占别人的锁需要 TTL 过期**且**确认对方已死，而"对方是否已死"在崩溃恢复场景下
        无法证实——因此这里采取保守策略：非本主控持有的锁一律不碰，
        只把本主控遗留（hostname 匹配）且心跳超 TTL 的锁接管掉。
        未过 TTL 的锁不抢：那说明该锁可能是**本次**新拿的，抢自己等于自断。

        返回被接管的锁路径元组（空元组表示无遗留）。所有抢占都落 ``LOCK_STOLEN``
        事件（§16.1 第 3 条"抢占事件记 WARN 并写入双方日志"）。
        """
        if self._repo is None or self._executor_factory is None or self._layout is None:
            return ()
        stale: list[str] = []
        for task in self._repo.tasks_of_job(job.job_id):
            if task.final_state is not None:
                continue
            host = self._host_of(job, task)
            if host is None:
                continue
            lock_root = self._settings.lock.root
            lock_dir = self._layout.remote_lock_dir(
                task.host_id, task.device_id, lock_root=lock_root
            )
            meta_path = self._layout.remote_lock_meta(
                task.host_id, task.device_id, lock_root=lock_root
            )
            meta = self._read_remote_lock_meta(host, meta_path)
            if meta is None or not self._is_own_stale_lock(meta):
                continue
            executor = self._executor_factory(host)
            # ⚠️ 远端路径必须 quote：设备 id 由 BDF / 序列号派生，一旦带上空格或 shell
            # 元字符，这条 rm -rf 的作用范围就不再可控。
            executor.run(
                f"rm -rf {shlex.quote(lock_dir)}", timeout=self._settings.timeout.command_timeout
            )
            stale.append(lock_dir)
            self._state.append_event(
                self._state.build_event(
                    task,
                    name=TaskEventName.LOCK_STOLEN,
                    message=f"恢复扫描接管本主控遗留的陈旧设备锁（心跳超 TTL）：{lock_dir}",
                )
            )
        return tuple(stale)

    # ------------------------------------------------------------------ #
    # 3. 单 Task 判定
    # ------------------------------------------------------------------ #
    def decide(
        self, task: UpgradeTask, *, live_device: Device | None, deadline_reached: bool = False
    ) -> RecoveryPlan:
        """单 Task 判定；``deadline_reached`` 时一律转人工介入。

        判定树（§15.1 第 4 条逐字实现，回滚相关分支已按"回滚功能停用"改写）：

        .. code-block:: text

            实测版本 == 目标版本             → MARK_SUCCESS（无论命令是否曾返回）
            实测版本 == 原版本 且 已越界     → NEED_MANUAL（回滚已停用）
            实测版本 == 原版本 且 未越界     → MARK_ABORTED（约束 5）
            实测版本 == 原版本 且 已刷未激活 → RESUME_ACTIVATE
            实测版本 三者皆非（中间态）      → NEED_MANUAL
            版本读不到 / 超时                → NEED_MANUAL

        **顺序不可调换**：必须先判"是否已达目标"。若先判"已越界 → 需人工处置"，
        就会出现"固件其实已刷成功却被判人工介入"的荒谬结果——而 §15.1 第 4 条
        恰恰是为"命令已发、结果未知"设计的，其第一分支就是"版本已变更至目标值 → SUCCESS"。

        ``deadline_reached``（整体超时兜底）：超时一律 ``NEED_MANUAL``，
        **不是**"判失败然后重刷"（§15.2 第 4 条：禁止仅凭超时判失败后立刻重刷）。
        """
        checks = self._component_versions(task, live_device)
        observed = _versions_text(checks, "observed")

        if deadline_reached:
            return RecoveryPlan(
                task_id=task.task_id,
                action=RecoveryAction.NEED_MANUAL,
                observed_version=observed,
                reason="恢复判定整体超时，禁止无限等待，转人工介入（§15.1 第 4 条兜底）",
            )
        if live_device is None:
            return RecoveryPlan(
                task_id=task.task_id,
                action=RecoveryAction.NEED_MANUAL,
                observed_version=None,
                reason="重新 Discovery 未能定位该设备（BDF/serial 均未命中），无法判定真实版本",
            )

        # 「设备在线但读不到版本」**按组件判**：只升 CPLD 的 Task 要去读 cpld_version；
        # 同升时任一组件读不到，就没有第二个读数能替它作证 —— 一律转人工。
        unreadable = [item for item in checks if item.observed is None]
        if unreadable:
            reason = "设备在线但版本读取失败，无法判定，转人工介入"
            if len(checks) > 1:
                labels = "、".join(item.label for item in unreadable)
                reason = f"设备在线但 {labels} 的版本读取失败，无法判定，转人工介入"
            return RecoveryPlan(
                task_id=task.task_id,
                action=RecoveryAction.NEED_MANUAL,
                observed_version=None,
                reason=reason,
            )

        target = _versions_text(checks, "target")
        original = _versions_text(checks, "original")
        crossed = task.flash_boundary_crossed or task.state in POST_FLASH_STATES

        # 「已达目标」必须**每个**组件都到：只判其中一个（旧口径固定读 firmware_version）
        # 会把"CPLD 没刷成、固件刷成了"判成成功 —— 而 §15.1 第 4 条首分支的前提是
        # "硬件真实状态已是目标态"。
        if all(item.target and version_equal(item.observed, item.target) for item in checks):
            return RecoveryPlan(
                task_id=task.task_id,
                action=RecoveryAction.MARK_SUCCESS,
                observed_version=observed,
                reason=f"实测版本 {observed} 已达目标 {target}，判成功（§15.1 第 4 条首分支）",
            )

        if all(item.original and version_equal(item.observed, item.original) for item in checks):
            if not crossed:
                return RecoveryPlan(
                    task_id=task.task_id,
                    action=RecoveryAction.MARK_ABORTED,
                    observed_version=observed,
                    reason=(
                        f"实测版本 {observed} 仍为原版本，且未越过 FLASH_BOUNDARY —— "
                        "设备未被写操作触碰，判 ABORTED（约束 5）"
                    ),
                )
            if self._needs_activation(live_device, task):
                return RecoveryPlan(
                    task_id=task.task_id,
                    action=RecoveryAction.RESUME_ACTIVATE,
                    observed_version=observed,
                    reason=(
                        f"实测版本 {observed} 仍为原版本，但设备处于待激活中间态 → 补发激活命令"
                    ),
                )
            # 回滚功能已停用（2026-09-29）：原判 ``ENTER_ROLLBACK``（进回滚链路），
            # 现一律转人工处置 —— 该分支在语义上本就是"无法自动决策"。
            return RecoveryPlan(
                task_id=task.task_id,
                action=RecoveryAction.NEED_MANUAL,
                observed_version=observed,
                reason=(
                    f"已越过 FLASH_BOUNDARY 但实测版本仍为原版本 {observed} → 需人工介入（§15.1 第 4 条）"
                ),
            )

        # 既不等于目标、也不等于原版本：中间态 / 第三方版本 —— 无法自动决策
        return RecoveryPlan(
            task_id=task.task_id,
            action=RecoveryAction.NEED_MANUAL,
            observed_version=observed,
            reason=(
                f"实测版本 {observed} 既不等于目标 {target} 也不等于原版本 {original}，"
                "属未知中间态，转人工介入"
            ),
        )

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _component_versions(
        self, task: UpgradeTask, live_device: Device | None
    ) -> tuple[_ComponentVersion, ...]:
        """逐组件的（实测 / 目标 / 原版本）三元组 —— 恢复判定版本取值的**唯一口径**。

        为什么必须按组件：``Device`` 上固件与 CPLD 是两个独立版本号
        （:meth:`Device.version_of`），而 Task 的单值视图在多组件下是**报错**。
        旧实现固定读 ``firmware_version``，于是"只升 CPLD"的 Task 拿固件版本去比
        CPLD 目标（错位），同升的 Task 则只要越过这一步就直接崩。

        0 组件的历史行仍按单值口径（等价于一个固件组件）—— 行为逐字不变；
        ``live_device is None`` 返回空元组，由调用方的"未定位设备"分支先接管。
        """
        if live_device is None:
            return ()
        components = getattr(task, "components", ())
        if components:
            return tuple(
                _ComponentVersion(
                    component=item.component,
                    observed=live_device.version_of(item.component),
                    target=item.target_version,
                    original=item.original_version,
                )
                for item in components
            )
        return (
            _ComponentVersion(
                component=Component.FIRMWARE,
                observed=live_device.version_of(Component.FIRMWARE),
                target=getattr(task, "target_version", None),
                original=getattr(task, "original_version", None),
            ),
        )

    @staticmethod
    def _needs_activation(device: Device, task: UpgradeTask) -> bool:
        """设备是否处于"已刷未激活/待重启"中间态。

        判据取自**Adapter 实测元数据**（``metadata`` 中的激活标记），不得由 Manifest
        声明推断——§15.1 之所以区分"补发激活"与"转回滚"，正是因为二者动作相反：
        补发激活假定固件已写入只差激活，转回滚则会把已写入的固件刷掉。
        元数据缺失时**保守判否**（转回滚而非补发激活）：回滚是"回到已知安全态"，
        而错误的补发激活会把设备推到一个谁也不确定的状态。
        """
        if not task.reboot_required:
            return False
        metadata = device.metadata or {}
        for key in ("activation_pending", "pending_activation", "needs_activate"):
            value = metadata.get(key)
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                return value.strip().lower() in {"1", "true", "yes"}
        return False

    def _rediscover(self, job: UpgradeJob, task: UpgradeTask) -> Device | None:
        """重新 Discovery 读该设备真实状态（§15.1 第 2 条）。

        未注入 Adapter 工厂时返回 ``None``（判定将转 ``NEED_MANUAL``）：
        **宁可不判，不可瞎判**——恢复期的"猜"会直接导致错误回滚。

        设备定位优先级与 :func:`~firmware_manager.identity.derive_device_id` 同源：
        ``device_id`` → ``pci_address`` → ``serial``，实现收敛在
        :func:`~firmware_manager.identity.match_by_identity`（全仓唯一）。用 BDF/serial 兜底是必要的：
        崩溃重启后重 Discovery 可能因 board_id 读取时序差异派生出不同的
        ``device_id`` 后缀，若只认 ``device_id`` 会把同一张卡判成"设备不存在"，
        进而错误地走人工介入。
        """
        adapter_name = task.adapter or ""
        # ``task.adapter`` 为空（老库里的 Task 没记这一列）时**不能**把空串丢给
        # ``get_adapter`` —— 那会抛"未注册的 Adapter"，把整场恢复扫描带崩。
        if self._adapter_factory is None or not adapter_name:
            return None
        host = self._host_of(job, task)
        if host is None:
            return None
        try:
            adapter = self._adapter_factory(host, adapter_name)
            result = adapter.discover()
        except Exception:
            # 宁可不判（→ NEED_MANUAL），也不让一台连不上的主机把整场恢复拖垮。
            return None
        if not result.is_success:
            return None
        # Adapter 的发现结果是**字典列表**（payload["devices"]），不是 Device 对象。
        # 2026-10-12：这里原本写的是 result.ok / result.devices —— ok 是 AdapterResult 的
        # **classmethod**（恒真），而 devices 这个属性根本不存在，于是这一行必然抛
        # AttributeError。它在 P0-7 接线之前是**死代码**，所以从没被触发；接上 CLI 之后
        # 它就是恢复扫描 happy path 上的第一颗雷（scan 当时也没有兜底 catch）。
        raw_devices = [dict(item) for item in result.payload.get("devices", ())]
        if not raw_devices:
            return None
        # 必须过 to_devices 做身份校验与枚举转换：直接读字典里的 device_id 会绕过
        # §12 R25 的身份校验，而这里判错的代价是"刷错卡"。
        from ..discovery.engine import DiscoveryEngine

        try:
            devices = DiscoveryEngine(host=host, settings=self._settings).to_devices(
                raw_devices, adapter_name=adapter_name, adapter=adapter
            )
        except ValueError:
            # 带病身份数据（缺 device_type / 身份非法）→ 宁可不判，交人工。
            return None
        return match_by_identity(
            devices,
            device_id=task.device_id,
            pci_address=task.pci_address,
            serial=task.serial,
        )

    def _host_of(self, job: UpgradeJob, task: UpgradeTask) -> Host | None:
        """取 Task 所属 Host —— **不从 SQLite 反查**。

        :class:`~firmware_manager.database.repository.Repository` 只持久化
        Device / Job / Task / Event；Host 携带凭据（``SecretStr``），按 §7 安全基线
        **不得入库**，故恢复扫描必须由调用方注入 Inventory。
        ``job.host_ids`` 只是身份列表（无认证信息），不能凭它构造可连接的 Host——
        这里若拿不到带凭据的 Host 就返回 ``None``，让判定走 ``NEED_MANUAL``，
        绝不用 ``task.host_id`` 现造一个空 Host 去"试连"（那会制造无意义的认证失败）。
        """
        for host in self._inventory:
            if host.id == task.host_id:
                return host
        return None

    def _read_remote_lock_meta(self, host: Host, meta_path: str) -> dict[str, str] | None:
        """读取目标机上的锁元数据（失败返回 ``None``，不抛错）。

        三处细节都是踩过的：

        * **路径必须 shlex.quote**（P1-11）：``device_id`` 由 BDF / 序列号派生，可能带上
          空格或 shell 元字符，裸拼接让这条 ``cat`` 的作用范围不再可控。
        * **必须用 ``raw_stdout`` 解析**（P1-9）：``RemoteExecutor.run`` 返回的 ``stdout``
          已被脱敏改写，而脱敏正则不区分"这是给机器解析的 JSON"——主控主机名一旦撞上
          凭据规则，JSON 结构就被破坏 → 解析失败 → 锁被当成"无主"→ 永远不回收，
          崩溃后重启被自己的残锁挡住。故先取未脱敏原文解析，再把**解析出的字段值**
          逐个 ``redact``（与 ``TaskRunner._lock_meta`` 同口径：只脱值，不脱键名）。
        * **解析委托给预检同一份** :func:`~firmware_manager.core.preflight.checks._parse_meta`
          （``key=value`` 与 JSON 都认），不再各写一套 —— 两套解析的漂移正是
          "写侧 JSON、读侧只认 key=value"那类静默失效的来源。

        解析失败一律返回 ``None``，交由 :meth:`_is_own_stale_lock` 判否
        （**不抢无法证明归属的锁**）。
        """
        if self._executor_factory is None:
            return None
        from ...logstore.redact import redact
        from ..preflight.checks import _parse_meta

        try:
            executor = self._executor_factory(host)
            result = executor.run(
                f"cat {shlex.quote(meta_path)} 2>/dev/null",
                timeout=self._settings.timeout.command_timeout,
            )
        except Exception:
            # 保守判否：证明不了归属的锁一律不动（§16.1 只允许抢心跳超时的锁），
            # 同样不让一台不可达的主机把整场恢复扫描带崩。
            return None
        raw_stdout = result.raw_stdout if result.raw_stdout is not None else result.stdout
        if result.return_code != 0 or not raw_stdout.strip():
            return None
        parsed = _parse_meta(raw_stdout)
        if not parsed:
            return None
        return {key: redact(value) for key, value in parsed.items()}

    def _is_own_stale_lock(self, meta: dict[str, str]) -> bool:
        """锁是否为本主控遗留且心跳已超 TTL。

        元数据由 :class:`~firmware_manager.core.executor.runner.TaskRunner` 写入，
        字段为 ``controller_host`` / ``heartbeat_at``。缺字段时**判否**（不抢）：
        无法证明归属就不能动别人的锁（§16.1 第 3 条只允许抢占"心跳超时"的锁）。

        **键名必须兼容 ``controller_host``**：写侧（``TaskRunner._lock_meta_text``）
        一直写这个键，而这里此前只认 ``owner_hostname`` —— 于是 ``owner`` 恒为
        ``None``，本方法恒返回 ``False``，"恢复扫描接管本主控遗留的陈旧锁"
        整条链路失效（崩溃后重启会被自己的残锁挡住，只能人工清）。保留
        ``owner_hostname`` / ``hostname`` 作为兼容读，避免旧版本写下的锁判不出来。

        TTL 取 ``settings.lock.ttl``（与执行期一致）；心跳时间戳按 UTC 解析，
        无时区信息时按 UTC 处理（主控时间戳一律 UTC，§23）。
        """
        owner = meta.get("controller_host") or meta.get("owner_hostname") or meta.get("hostname")
        heartbeat = meta.get("heartbeat_at")
        if not owner or not heartbeat:
            return False
        if owner != self._console_host:
            return False
        try:
            stamp = datetime.fromisoformat(heartbeat)
        except ValueError:
            return False
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        return age > self._settings.lock.ttl

    @staticmethod
    def is_crossed(task: UpgradeTask) -> bool:
        """便捷判定：Task 是否已越过 FLASH_BOUNDARY（§14 约束 5 的公开判据）。"""
        return task.flash_boundary_crossed or task.state in POST_FLASH_STATES

    @staticmethod
    def default_ttl_seconds() -> int:
        """锁 TTL 的默认值（配置缺失时的兜底，供 CLI 显示）。"""
        return DEVICE_LOCK_TTL_SECONDS
