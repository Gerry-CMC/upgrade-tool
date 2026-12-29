"""``TaskRunner`` —— 单设备 Task 的状态机推进（PRD §14 / §15.1 / §15.3 / §17.3）。

每个阶段一个方法，转移一律经 :func:`~firmware_manager.core.executor.fsm.assert_transition`
（非法转移必须被拒绝）并由 State Manager 落一条 :class:`TaskEvent`。

**dry-run 范围（§21）**：执行 Discover → Match → Plan → Preflight → Backup(只读采集)，
**跳过 Upload / Upgrade / Reboot**，并校验 Manifest 完整性，不刷写任何硬件。
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Final

from ...config import Settings
from ...constants import (
    COMPONENT_LABELS,
    ERROR_CODES,
    Component,
    ComponentOutcome,
    DeviceType,
    ErrorCode,
    RiskLevel,
    RollbackPath,
    RollbackResult,
    TaskFsmState,
    TaskStage,
)
from ...core.models.device import Device
from ...core.models.host import Host
from ...core.models.job import UpgradeJob
from ...core.models.manifest import FirmwareManifest
from ...core.models.plan import COMPONENT_ORDER, UpgradePlanEntry
from ...core.models.task import TaskComponent, UpgradeTask, firmware_subject
from ...core.models.task_event import TaskEventName
from ...errors import FwManagerError
from ...identity import match_by_identity
from ...logstore.log_manager import LogManager, LogRecord
from ...logstore.redact import redact
from ...versioning import version_compare
from .fsm import TERMINAL_TASK_STATES, assert_transition, next_states
from .quiet_output import quiet_display_record
from .upload_cache import UploadCache

if TYPE_CHECKING:  # 仅类型引用：避免 transport <-> core 循环导入
    from pathlib import Path

    from ...adapters.base import DeviceAdapter
    from ...catalog import ProductModel
    from ...core.models.adapter_result import AdapterResult
    from ...database.repository import Repository
    from ...firmware_repo.repository import FirmwareRepository
    from ...paths import Layout
    from ...transport.executor import RemoteExecutor
    from ...transport.ssh import SSHManager
    from ..backup.manager import BackupManager, BackupSet
    from ..oob_power import OobPowerResult
    from ..preflight.checks import PreflightEngine, PreflightReport
    from ..state.state_manager import StateManager
    from ..verify.verifier import VerifyEngine

__all__ = ["TaskRunner"]


# ======================================================================
# 崩溃收口：由 §14 转移表推导的"走到合法终态"路径（不手写白名单，避免漂移）
# ======================================================================
#: 收口**不得**声称的终态：主控自身异常既不代表"刷成功了"，也不代表"回滚成功了"。
_CRASH_FORBIDDEN_TERMINALS: Final[frozenset[TaskFsmState]] = frozenset(
    {TaskFsmState.SUCCESS, TaskFsmState.ROLLBACK_SUCCESS}
)

#: 收口终态的诚实度序（数字越小越优先）。理由与 :meth:`TaskRunner._fail_post_flash` 同源：
#: "设备是否真丢了、主机是否真失联"属**需要证据**的结论，那些终态归探测环节判定，
#: 不能凭一个异常就下终局结论；flash 前的收口则一律 ``ABORTED``（约束 5）。
_CRASH_TERMINAL_RANK: Final[dict[TaskFsmState, int]] = {
    TaskFsmState.ABORTED: 0,
    TaskFsmState.BLOCKED: 1,
    TaskFsmState.FAILED: 2,
    TaskFsmState.FAILED_CONNECT: 3,
    TaskFsmState.FAILED_DISCOVERY: 3,
    TaskFsmState.STALE_PLAN: 3,
    TaskFsmState.NO_MATCH: 3,
    TaskFsmState.UNSUPPORTED: 3,
    TaskFsmState.CANCELLED: 4,
    TaskFsmState.ROLLBACK_FAILED: 5,
    TaskFsmState.HOST_UNREACHABLE: 6,
    TaskFsmState.DEVICE_LOST: 7,
}

#: 途经这两个状态要额外计罚：``StateManager`` 会在进入它们时置
#: ``flash_boundary_crossed`` / ``upgrade_attempt``（即"声称 flash 已下发"）。
#: 只在别无合法出路时才允许经过它们（收口本身**绝不**去写设备）。
_CRASH_PENALIZED_HOPS: Final[frozenset[TaskFsmState]] = frozenset(
    {TaskFsmState.FLASH_BOUNDARY, TaskFsmState.UPGRADING}
)

#: 收口搜索的最大跳数（转移表里有环，如 ``VERIFYING ↔ UPGRADED``；表内最长必走路径远短于此）。
_CRASH_MAX_HOPS: Final[int] = 6

#: 目标机时钟回拨的判定容差（秒）。锁目录年龄**小于**这个负值才认定"时钟被回拨"：
#: ``stat`` 与 ``date`` 是两次独立取时，秒级截断会让刚建出来的目录出现 -1s 这种抖动，
#: 不能当成时钟问题来报警。容差取一个心跳周期，与孤儿判定的粒度同量纲。
_LOCK_CLOCK_SKEW_TOLERANCE_SECONDS: Final[int] = 30

#: flash 命令**成功返回后**、进入后续存在性探测/版本校验前的设备稳定等待秒数。
#: 刷写（尤其带 ``resetnow`` 的网卡/RAID）会让设备复位、驱动重载，若立刻跑
#: ``show`` 读版本会撞上"驱动未就绪（ioctl 失败，回显全 ``-``）"的**暂态**而误判
#: 校验失败（现场：sxe2cli 刷完即 ``Ioctl failed`` 退出码 1，几分钟后手动回读正常）。
#: 这一段**所有适配器共用**（NIC/RAID/HBA/Switch 一律等），不区分是否带 resetnow。
POST_FLASH_SETTLE_SECONDS: Final[int] = 10

#: 升级后校验重读版本时，遇到"设备未就绪（厂商 ``show`` 退出码非 0 / 回显全 ``-``
#: / 版本读不到）"的**暂态**时，额外重试的轮数。现场：sxe2cli 刷完 ``resetnow`` 后立刻
#: ``show`` 会因驱动重载而 ``Ioctl failed``（退出码 1）、版本列为 ``-``，几十秒后自愈；
#: 一次读不到就判 ``VERIFY_VERSION_MISMATCH`` 会把一次成功的升级误杀。
#: 与 :data:`POST_FLASH_VERIFY_RETRY_INTERVAL_SECONDS` 相乘即最长等待（5×10=50s）。
POST_FLASH_VERIFY_RETRY_ROUNDS: Final[int] = 5

#: :data:`POST_FLASH_VERIFY_RETRY_ROUNDS` 每轮重试前的等待秒数（也是"再下发一次厂商
#: ``show`` 重读版本"的间隔）。受 Task 总超时约束，不会越过 ``self._deadline``。
POST_FLASH_VERIFY_RETRY_INTERVAL_SECONDS: Final[int] = 10

#: 带外冷启动下发的**有界**重试次数（2026-10-19 B 项，§14 决策 D3）。
#: 只在 resend_safe 为 True（写请求确定没生效）时重发；一旦 resend_safe 为 False
#: （可能已生效），重发就是把一次冷启动做成两次掉电 —— 改为只读真相确认。
OOB_POWER_CYCLE_ATTEMPTS: Final[int] = 3


def lock_clock_skew_note(lock_age: int | None, lock_dir: str) -> str:
    """锁目录年龄为负（目标机时钟被回拨）时给阻断文案追加的诊断；正常则返回空串。

    **为什么值得单列一条诊断**：年龄判据一旦为负，陈旧判定与孤儿回收**整体失效** ——
    那把锁不会因为等够 TTL 而自愈，设备会一直被 ``LOCK_HELD`` 挡住。现场原先只看到
    "被 unknown/unknown 占用"，既不知道等下去有没有用、也不知道该动什么。
    这里把"为什么"和"下一步动哪儿"一次说清（§29 一跳信息）。

    纯函数（不碰远端）：判据与文案可以脱离真机直接单测。
    """
    if lock_age is None or lock_age > -_LOCK_CLOCK_SKEW_TOLERANCE_SECONDS:
        return ""
    return (
        f"。注意：目标机锁目录年龄实测为 {lock_age}s（负值＝目标机时钟被回拨/重置），"
        "陈旧判定不可信、锁不会自愈；确认没有其他主控在刷这张卡后，"
        f"人工清理 {lock_dir} 即可解除"
    )


def crash_convergence_path(source: TaskFsmState) -> tuple[TaskFsmState, ...]:
    """从 ``source`` 出发的一条**逐跳合法**的收口路径（终点为终态）；无路可走返回空元组。

    排序键 ``(跳数, 经过分界的惩罚, 终态诚实度)``：先要短 —— 短路径恰好就是各阶段的
    **法定失败出口**（连接段→``FAILED_CONNECT``、重启段→``HOST_UNREACHABLE``、
    存在性探测段→``DEVICE_LOST``），长路径反而会把没做过的环节（验证、回滚）写成一串事件；
    同长再比“少走 ``FLASH_BOUNDARY`` / ``UPGRADING``”（它们会声称 flash 已下发）。
    由 :func:`~firmware_manager.core.executor.fsm.next_states` 推导，
    因此转移表一改，收口口径自动跟着改（不会出现"表里已无这条路、白名单还写着"）。
    """
    candidates: list[tuple[int, int, int, tuple[TaskFsmState, ...]]] = []

    def walk(state: TaskFsmState, path: list[TaskFsmState], penalty: int) -> None:
        if len(path) >= _CRASH_MAX_HOPS:
            return
        for target in sorted(next_states(state), key=lambda item: item.value):
            if target in path or target in _CRASH_FORBIDDEN_TERMINALS:
                continue  # 去环；也不把"成功"当收口出口
            hop_penalty = penalty + (1 if target in _CRASH_PENALIZED_HOPS else 0)
            if target in TERMINAL_TASK_STATES:
                rank = _CRASH_TERMINAL_RANK.get(target, 99)
                candidates.append((len(path) + 1, hop_penalty, rank, (*path, target)))
                continue
            walk(target, [*path, target], hop_penalty)

    walk(source, [], 0)
    if not candidates:
        return ()
    return min(candidates, key=lambda item: item[:3])[3]


def _device_version_readable(device: Device | None) -> bool:
    """设备快照里能否读到非空的固件版本号。

    升级后校验的"设备是否就绪"就按这一条判：厂商 ``show`` 退出码非 0（ioctl 失败）
    或回显全 ``-`` 时，发现层解析出的设备**没有** ``firmware_version``（也拿不到
    canonical 形式），即视为"未就绪"，交给 :meth:`TaskRunner._refresh_until_ready` 重试。
    """
    if device is None:
        return False
    return bool((device.firmware_version or device.firmware_version_canonical or "").strip())


#: 退回"刷写前快照"时必须清空的**版本**字段：它们不是本次实测值。
#: 只清版本，保留身份（BDF/serial/device_id）与健康度 —— 后者对验证仍有意义。
_STALE_VERSION_FIELDS: Final[tuple[str, ...]] = (
    "firmware_version",
    "firmware_version_canonical",
    "cpld_version",
    "backup_bank_version",
)


def _without_stale_versions(device: Device) -> Device:
    """把"刷写前快照"上的版本字段清空，得到一个**没有实测版本**的等价设备。

    为什么不能直接把旧快照交给验证引擎：``VerifyEngine`` 会把
    ``device.firmware_version`` 当作"实测版本"写进结论与报告。升级后重发现失败时，
    那个值其实是**刷写前**的读数 —— 报出去就成了"实测 2.8.0.2"，而设备可能早已是
    2.10.0.7（现场 2026-10-22）。清空后引擎按"实测 未知"fail-closed：既没有放过，
    也没有编造一个数字；健康/配置判据仍用这份快照（身份字段原样保留）。
    """
    return device.model_copy(update=dict.fromkeys(_STALE_VERSION_FIELDS))


#: ``payload`` / ``task_updates`` 里允许出现的**旧单值组件键**（组件化升级，2026-10-15）。
#:
#: 这些键自本次改动起不再是 Task 的字段，但执行链路仍在用它们回填实测值
#: （``_match`` / ``_plan_guard`` / ``_preflight`` 都传 ``payload={"target_version": ...}``，
#: 发现阶段的 ``device_update`` 还会写 ``current_version``）。
#:
#: 而 ``model_copy(update=...)`` **既不校验字段也不认属性**：直接塞进去只会落进
#: ``__dict__``，再被同名 property 遮住 —— 表现是「更新被无声丢弃」，比报错危险得多。
#: 所以旧键必须经 :func:`route_legacy_component_keys` 折进 ``components``。
_LEGACY_COMPONENT_KEYS: tuple[str, ...] = (
    "component",
    "current_version",
    "original_version",
    "target_version",
    "firmware_id",
    "firmware_sha256",
)

_LEGACY_COMPONENT_FIELD_REMAP: dict[str, str] = {
    "firmware_id": "manifest_id",
    "firmware_sha256": "image_sha256",
}

#: 旧键里带**固件语义**的两个：它们记录的一直是"卡的固件版本"，而不是某个组件的版本。
#: 归属规则见 :func:`route_legacy_component_keys` —— 落点不是固件主体时**不得**折入。
_FIRMWARE_SEMANTIC_LEGACY_KEYS: Final[tuple[str, ...]] = ("current_version", "original_version")


def route_legacy_component_keys(task: UpgradeTask, updates: dict[str, object]) -> None:
    """把旧单值组件键并入 ``components``（原地改 ``updates``）。

    ``components`` 是唯一真源；这里是**写入兼容层**。归属规则：

    * **单组件 Task** → 并入那一个组件（旧键在单组件下语义无歧义）；
    * **多组件 Task** → 并入**固件主体**那一个组件（这几个旧键的历史语义就是「固件」）。
      需要精确到某个组件的新代码必须**直接给** ``components``，不要用旧键 ——
      不然会出现「以为是 CPLD、实际写进了固件」的静默错位；
    * **单组件且不是固件主体**（典型：只升 CPLD）→ ``current_version`` /
      ``original_version`` **不并入**，见下方说明。
    """
    legacy = {key: updates.pop(key) for key in _LEGACY_COMPONENT_KEYS if key in updates}
    if not legacy:
        return
    base = task.components[0] if task.components else TaskComponent()
    if len(task.components) > 1:
        base = next(
            (item for item in task.components if item.component is Component.FIRMWARE),
            task.components[0],
        )
    # ``current_version`` / ``original_version`` 两个旧键记录的**一直是卡的固件版本**
    # （组件化之前设备上只有一个版本号）。落点不是固件主体时，折进去就是把固件版本写进
    # CPLD 的实测值/基准 —— 2026-10-16 现场 JOB-20261016T060701 里 cpld 组件的
    # 「升级前基准」显示 2.10.0.7（固件版本）正是这么来的。此处**丢弃**而不是改写：
    # 这两个值必须按组件取字段（见 :func:`apply_device_versions`），留空好过写错。
    if base.component is not Component.FIRMWARE:
        for key in _FIRMWARE_SEMANTIC_LEGACY_KEYS:
            legacy.pop(key, None)
    merged: dict[str, object] = {}
    for key, value in legacy.items():
        field = _LEGACY_COMPONENT_FIELD_REMAP.get(key, key)
        merged[field] = Component(value) if field == "component" else value
    existing = task.components or (base,)
    updates["components"] = tuple(
        item.model_copy(update=merged) if item is base else item for item in existing
    )


def firmware_baseline_missing(task: UpgradeTask) -> bool:
    """旧单值 ``original_version`` 基准是否还没记（组件化后按**固件主体**看）。

    不能直接用 ``task.original_version``：多组件下那条单值视图是**报错**而不是返回
    ``None``（见 :meth:`UpgradeTask._sole_component`），拿它当判据会让「CPLD + 固件
    同升」在发现后的第一次转移就抛 ValueError —— 该功能因此一步都走不出去
    （2026-10-16 实测复现）。
    """
    if not task.components:
        return task.original_version is None
    subject = next(
        (item for item in task.components if item.component is Component.FIRMWARE),
        task.components[0],
    )
    return not subject.original_version


def apply_device_versions(
    components: tuple[TaskComponent, ...], device: Device
) -> tuple[TaskComponent, ...]:
    """把发现期实测版本**按组件**回填进各组件（组件化升级，2026-10-16）。

    为什么必须按组件取：``Device`` 上固件与 CPLD 是两个独立版本号，
    :meth:`Device.version_of` 是这条映射的唯一归属。只写旧单值键的话，对"只升 CPLD"
    的单组件 Task 来说那个组件就是 CPLD —— 实测值与基准都会变成固件版本，
    而真正的 CPLD 读数谁都看不到（校验阶段随即以「实测 未知」收场）。

    ``original_version`` 只在为空时补：它是计划期锁定的升级前基准，设备一旦被刷过，
    实测值就不再是"升级前"了 —— 已有值不得覆盖。
    """
    updated: list[TaskComponent] = []
    for item in components:
        measured = device.version_of(item.component)
        fields: dict[str, object] = {"current_version": measured}
        if measured and not item.original_version:
            fields["original_version"] = measured
        updated.append(item.model_copy(update=fields))
    return tuple(updated)


def component_snapshot_sha256(task: UpgradeTask, manifest: FirmwareManifest | None) -> str | None:
    """本 Manifest 对应的**组件**镜像快照哈希（执行前一致性校验用，§17.2 第 2 项）。

    组件化之后"Task 快照"只能是某个组件的快照：Task 上的单值 ``firmware_sha256`` 在多组件
    下是报错，而且它恒描述固件主体。找不到对应组件时返回 ``None``（历史 0 组件行退回旧单值
    口径），调用方据此**跳过**该项校验 —— 判据缺失就不判，不臆造一个哈希出来。
    """
    if manifest is not None:
        matched = next(
            (item for item in task.components if item.component is manifest.component), None
        )
        if matched is not None:
            return matched.image_sha256
    if not task.components:
        # 历史 0 组件行：只有单值口径可用（此时读单值视图不会抛）
        return task.firmware_sha256
    return None


def _component_label(component: Component) -> str:
    """组件的中文短名 —— 阻断/日志文案里必须说清是**哪个组件**出的问题。"""
    return COMPONENT_LABELS.get(component, getattr(component, "value", str(component)))


def _pair_progress_suffix(task: UpgradeTask, failed: Component) -> str:
    """组件同升刷到一半失败时，把「哪些已刷、哪个没刷」写进失败文案。

    为什么必须有：现场最需要知道的是**设备被写到了哪一步**。只报「CPLD flash 失败」
    会让人以为设备没被动过 —— 与 ``FLASH_BOUNDARY`` 存在的理由是同一条。
    """
    done = [
        _component_label(item.component)
        for item in task.components
        if item.outcome is ComponentOutcome.SUCCEEDED
    ]
    if not done:
        return ""
    return f"（{'、'.join(done)}已刷成功；{_component_label(failed)}未完成）"


#: 同主机固件复用：单次最多交给 Adapter 实测的候选路径数。
#: 候选越多，Adapter 侧逐条 ``sha256sum`` 的代价越大（第 k 台设备最多拿到 k-1 条，
#: 整体 O(N²) 哈希往返），而这条优化只是"省一次传输"；留少量候选足够命中复用。
_MAX_REUSE_CANDIDATES: Final[int] = 4


#: 目标机「本次启动」的唯一标识探针：每次开机重新生成，是**持久**的重启证据。
#: 放在模块层而非类属性 —— 下行门与回读方法在单测里会被以「替身 self」直接调用，
#: 类属性在替身上取不到，会被宽 except 静默吞成「没有证据」（本次实现踩过）。
_BOOT_ID_PROBE: Final[str] = 'echo "BOOT_ID=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)"'

#: 下行门判定依据（进等待说明，区分「亲眼看到掉线」与「看到它重新开机过」）。
_DOWN_EVIDENCE_OFFLINE: Final[str] = "offline"
_DOWN_EVIDENCE_BOOT_ID: Final[str] = "boot_id"


class TaskRunner:
    """单设备 Task 的执行器：把 §14 状态图翻译成一次线性推进。

    设计要点（为什么不是"一个大 run() 里写到底"）：

    * **阶段方法可单测**：每个 ``_xxx`` 接收并返回 ``UpgradeTask``（模型不可变），
      便于 §28 的"故障场景测试"逐段注入故障，而不必跑完整个 flash 流程；
    * **状态转移只有一条路径**：全部经 :class:`StateManager.transition`，
      FSM 校验与事件落库不会被绕过（约束 2 / §15.2）；
    * **前置失败绝不回滚**：``FLASH_BOUNDARY`` 之前的任何失败只收在
      ``ABORTED`` / ``BLOCKED``（约束 5）——设备没被写操作触碰过，
      多刷一次只会多一次真实风险；
    * **资源释放放在 finally**：异常退出路径也必须释放设备锁（§16.1 第 5 条）。
    """

    def __init__(
        self,
        *,
        job: UpgradeJob,
        host: Host,
        device: Device,
        settings: Settings,
        state: StateManager | None = None,
        repo: Repository | None = None,
        layout: Layout | None = None,
        firmware_repo: FirmwareRepository | None = None,
        entry: UpgradePlanEntry | None = None,
        products_path: Path | None = None,
        upload_cache: UploadCache | None = None,
        preflight_facts: dict[str, dict[str, object]] | None = None,
    ) -> None:
        self._job = job
        self._host = host
        self._device = device
        self._settings = settings
        self._state = state
        self._repo = repo
        self._layout = layout
        self._firmware_repo = firmware_repo
        #: 计划条目（计划驱动执行时提供，供 Preflight 的 plan 一致性检查与条目快照）。
        self._entry = entry
        #: 产品型号配置表路径（``config/products.yaml``）—— flash 命令模板的唯一来源。
        #: ``None`` 表示查不到表，此时一律用 Adapter 内置模板（不是错误）。
        self._products_path = products_path
        #: 本主机**已经上传过**的固件指纹集合（``(host_id, 固件sha256, 回滚sha256)``）。
        #:
        #: 同主机多张同型号卡用的是**同一份镜像**，而远端目录是
        #: ``<work_dir>/<job>/<task_id>/`` —— 卡与卡之间目录不同，于是每张卡都把同一个
        #: 文件重传一遍、并在远端重算一次哈希（真机上直接表现为"第二张卡又等了半分钟")。
        #: 这里按**主机**去重：第二次走同一份固件时，直接指向已上传的路径，跳过 SFTP。
        #:
        #: 只对**同一主机**去重（跨主机不能共享：远端目录在各自机器上）。集合由
        #: ``JobOrchestrator`` 创建并在该主机的各 TaskRunner 之间传递；**读写必须走**
        #: :class:`UploadCache`（内部带锁），否则同主机并发设备会与 ``add`` 竞态。
        self._upload_cache: UploadCache | None = upload_cache
        #: 本 Job 内**主机级**预检只读事实（磁盘余量 / 工具探测成功结论），由
        #: ``JobOrchestrator`` 按主机分桶注入；``None`` → 预检引擎用引擎私有的空字典
        #: （行为回到"每台设备各探一遍"的老路径，适用于未注入的测试装配）。
        self._preflight_facts = preflight_facts
        #: ``upgrade_command`` 的实际采用结论（供 flash 事件留痕），``None`` = 表里没写。
        self._flash_notice: str | None = None
        #: AC 完全掉电的**重启证据基线**（目标机 /proc/sys/kernel/random/boot_id）。
        #: 在把「请立即拔电」发给现场**之前**取一次；None = 没取到 → 退回旧口径
        #: （必须亲眼在采样里看到掉线）。
        self._reboot_baseline_boot_id: str | None = None
        #: 下行门最终凭哪条证据判定「机器掉过/重启过」：offline / boot_id / 空串。
        #: 只用于等待说明与超时归因 —— 判定本身仍只看 went_down 这个布尔。
        self._last_wait_down_evidence: str = ""
        #: 观测到离线时回调落下的新 Task（只有 AC 路径会写；调用方据此继续往下传）。
        self._task_after_down_gate: UpgradeTask | None = None
        #: ``BDF → 控制器绑定证据``（``{controller_index, model, serial}``）的一次性缓存。
        #:
        #: 为什么需要：这份证据要读**同一条只读命令**（``storcli64 /call show all`` /
        #: ``ps3cli /call show all``），而它在刷写前会被问两遍 ——
        #: :meth:`_controller_model_mismatch`（型号与序号对不对得上）与
        #: :meth:`_controller_binding_note`（"刷的是哪张卡"的留痕）。
        #: 现场一台机器上就是**三条一模一样的 ``/call show all``**，且第三条因为
        #: 取的时候 ``_stage`` 已经翻到 ``UPGRADE``，被记成了「刷写固件」——
        #: 用户据此怀疑"刷写命令被写成了 show all"（V1.13 现场反馈）。
        #:
        #: 只在**刷写前**这条窗口里读（两个调用方都在 ``_upgrade`` 的 drift 复校前后），
        #: 且证据是只读快照，同一次 ``_upgrade`` 里不会变，故按 BDF 缓存是安全的。
        self._binding_cache: dict[str, dict[str, str] | None] = {}
        #: 执行期资源（惰性建立，``finally`` 统一释放）。
        self._ssh: SSHManager | None = None
        self._executor: RemoteExecutor | None = None
        self._adapter: DeviceAdapter | None = None
        self._live_device: Device | None = None
        #: 刷后重定位前的老 BDF —— 只有 Switch 刷后重新枚举（_relocated_after_flash）会置位。
        #: ``None`` = 没发生重定位；留痕事件与丢失提示都以它为准（其它形态恒为 None）。
        self._relocated_from: str | None = None
        self._manifest: FirmwareManifest | None = None
        #: 本 Task **每个组件各自锁定**的 Manifest，按执行顺序（CPLD → 固件）。
        #: 单组件路径长度为 1；组件同升为 2。见 :meth:`_resolve_component_manifests`。
        self._component_cache: tuple[tuple[Component, FirmwareManifest], ...] = ()
        self._lock_acquired = False
        #: 本次持锁的唯一 nonce（写进 ``owner.meta``；抢占/续租后回读核对归属）。
        self._lock_nonce: str = ""
        #: 取锁时**固化**的锁目录路径。不能每次现算：``_lock_dir()`` 取的是
        #: ``_live_device`` 的 ``device_id``，而发现阶段可能把 live device 换成
        #: "带 serial 的 device_id" —— 释放/续租时现算就会指向另一个路径，
        #: 把真锁 Leak 在目标机上（同一次 Task 的取锁与释放必须是同一路径）。
        self._lock_dir_path: str = ""
        #: 取锁时刻（ISO8601）。续租只刷新 ``heartbeat_at``，不得改写 ``acquired_at``。
        self._lock_acquired_at: str = ""
        #: 设备锁后台续租线程（§16.1 第 3 条）。``None`` = 未启动或已停止。
        self._lock_heartbeat: threading.Thread | None = None
        self._lock_heartbeat_stop: threading.Event | None = None
        self._deadline: float | None = None
        #: 当前 Task 标识（供锁 meta 与远端工作目录拼接；**绝不参与设备身份**，§8 R1）。
        self._current_task_id: str = ""
        #: 当前步骤所属的 §19.1 阶段（"扫描设备 / 传送固件 / 刷写固件"…）。
        #: 每个步骤方法一进来就设置，观察点据此给远端命令记录定 stage。
        #:
        #: 默认值是 :data:`TaskStage.CONNECT` 而不是 ``STATE``：本对象建立后到
        #: :meth:`_connect` 之间的命令（建连、以及"执行通道就绪"那一步的产品表命令自证）
        #: 都属于"连接主机"这一步。用 ``STATE`` 当默认值会把它们记成「状态」，
        #: 现场翻日志时完全看不出那几条工具探测属于哪一步（V1.13 现场反馈）。
        self._stage: TaskStage = TaskStage.CONNECT
        #: 收窄发现失败、回退全量发现时的留痕（:meth:`_run_discovery` 写、
        #: :meth:`_discover` 落事件 —— 那里才拿得到 ``task``）。
        self._discovery_note: str | None = None
        #: 设备级日志落盘（``logs/<job>/<host>/<device>/*.log``，§19.1）。
        #:
        #: **这是 LogManager 写侧的唯一接入点**。此前 ``write_host`` / ``write_device``
        #: 全库没有调用者 —— 界面上写着"日志在 logs/<JOB_ID>/"，实际目录里永远只有
        #: ``job.log`` 的空壳与一份 plan 副本，设备被阻断后现场无从查证工具到底报了什么。
        #: 惰性建立：``Layout`` 缺省（单测直接构造 Runner）时不建，行为与从前一致。
        self._log_manager = (
            LogManager(layout=layout, settings=settings) if layout is not None else None
        )

    # ==================================================================
    # 主入口
    # ==================================================================
    def run(self, task: UpgradeTask) -> UpgradeTask:
        """驱动 Task 至最终状态（返回**新对象**，模型不可变）。

        整体超时（``overall_task_timeout``）兜底：到点后按当前阶段判失败出口，
        **不中途抛异常**（异常会让锁与连接泄漏，且掩盖真实归因）。

        超时之外的**未预期异常**同样不外抛：由 :meth:`_settle_crash` 沿转移表收口到合法
        终态。这不是"吞错"，而是补上本方法自己定的契约 —— 曾经一次
        ``IllegalStateTransition`` 穿透线程池，代价是整批中断、不出报告，**并在库里留下
        一条永不闭环的 Task**，把同一张卡此后每个 Job 都硬阻断成 ``TASK_CONFLICT``。
        """
        self._current_task_id = task.task_id
        self._deadline = time.monotonic() + self._settings.timeout.overall_task_timeout
        try:
            return self._advance(task)
        except Exception as exc:
            return self._settle_crash(task, exc)
        finally:
            self._release_lock(task)
            self._close_transport()

    #: 推进链上"步骤名 → 它落下的状态"。**顺序即推进顺序**，长度必须与
    #: :data:`_FORWARD_STEPS` 一致（有测试钉住）。
    _STEP_TARGET: dict[str, TaskFsmState] = {
        "connect": TaskFsmState.DISCOVERING,
        "discover": TaskFsmState.MATCHING,
        "match": TaskFsmState.PLAN_GUARD,
        "plan_guard": TaskFsmState.PREFLIGHT,
        "preflight": TaskFsmState.DEVICE_LOCK_ACQUIRE,
        "lock": TaskFsmState.BACKUP,
        "backup": TaskFsmState.UPLOADING,
    }

    #: 推进链的步骤名（顺序即顺序）。
    _FORWARD_STEPS: tuple[str, ...] = (
        "connect",
        "discover",
        "match",
        "plan_guard",
        "preflight",
        "lock",
        "backup",
    )

    #: "传入态 → 从哪一步开始跑"（:meth:`_resume_step` 的唯一依据）。
    #:
    #: 键是**某个步骤的入口态**，值是那个步骤**本身**，不是"下一步"：写成"下一步"
    #: 会漏掉入口步骤本身的副作用 —— ``PENDING`` 若续在 ``discover``，建连那一步
    #: 就被跳过，后面所有 SSH 调用都无从谈起（真机上表现为收口成 ``CANCELLED``）。
    #:
    #: ``CONNECTING`` / ``BACKUP`` 这类**步骤内部的入口态**同样映射到本步骤：
    #: 那表示"上一步已收尾、本步还没做完"，重进本步是幂等的（建连复用已有会话、
    #: 取锁是原子 ``mkdir``、备份重采一次只读快照）。
    #:
    #: ``UPLOADING`` 之后一律映射到 ``upload``：那一段的入口就是提交-轮询，
    #: 重做上传会再传一遍固件，与"断点已过"的事实不符。
    #:
    #: 这张表与 :data:`TASK_FSM_TRANSITIONS` 的一致性由
    #: ``tests/test_runner_resume.py`` 逐条断言（每个入口态都必须能合法走到本步目标），
    #: 免得转移表改了而这里悄悄漂开。
    _STEP_ENTRY: dict[TaskFsmState, str] = {
        TaskFsmState.PENDING: "connect",
        TaskFsmState.CONNECTING: "connect",
        TaskFsmState.DISCOVERING: "discover",
        TaskFsmState.MATCHING: "match",
        TaskFsmState.PLAN_GUARD: "plan_guard",
        TaskFsmState.PREFLIGHT: "preflight",
        TaskFsmState.DEVICE_LOCK_ACQUIRE: "lock",
        TaskFsmState.BACKUP: "backup",
        TaskFsmState.UPLOADING: "upload",
        TaskFsmState.UPLOAD_VERIFY: "upload",
        TaskFsmState.FLASH_BOUNDARY: "upload",
        TaskFsmState.UPGRADING: "upload",
        TaskFsmState.UPGRADE_FAILED: "upload",
        TaskFsmState.REBOOT_DECISION: "upload",
        TaskFsmState.REBOOT_RISK_CONFIRM: "upload",
        TaskFsmState.AWAIT_MANUAL: "upload",
        TaskFsmState.REBOOTING: "upload",
        TaskFsmState.WAIT_REBOOT: "upload",
        TaskFsmState.RECONNECT: "upload",
        TaskFsmState.DEVICE_PRESENCE_PROBE: "upload",
        TaskFsmState.DEVICE_LOST_PROBE: "upload",
        TaskFsmState.VERIFYING: "upload",
        TaskFsmState.ROLLBACK_DECISION: "upload",
        TaskFsmState.ROLLBACK_PRECHECK: "upload",
        TaskFsmState.ROLLBACK_UPLOADING: "upload",
        TaskFsmState.ROLLBACK_EXECUTING: "upload",
        TaskFsmState.ROLLBACK_VERIFYING: "upload",
    }

    def _resume_step(self, state: TaskFsmState) -> str:
        """传入态 → 从哪一步接着走。

        映射见 :data:`_STEP_ENTRY`。未登记的态（转移表新增了状态而这里没跟上）
        退回最后一档 —— 宁可把剩下该做的做完，也不要凭空跳过一个步骤；真正的
        兜底是随后的 :meth:`_transition`，非法跳转会在那里当场抛出。
        """
        return self._STEP_ENTRY.get(state, "upload")

    def _advance(self, task: UpgradeTask) -> UpgradeTask:
        """按**传入 Task 的当前态**决定从哪一步接着走（不只是"从头跑一遍"）。

        **为什么必须支持中途起始**：``run()`` 收到的不一定是全新的 ``PENDING`` Task。
        单测（与将来的断点恢复）会直接拿一个处于 ``BACKUP`` / ``UPLOADING`` 的 Task
        进来；若此时仍从头调 :meth:`_connect`，第一跳就是非法的
        ``BACKUP → CONNECTING``，整条链路在自己的入口处炸掉，收口只能把它记成
        ``BLOCKED`` —— 一个"没做错任何事"的任务被判阻断，且看不出真因。

        每一跳仍走 :meth:`_transition`，因此 FSM 校验与事件落库一条不少。
        """
        # ``UPGRADE_FAILED`` 是"flash 已下发但结果不合格"的**非终态**：续跑时绝不能
        # 回到 ``upload`` 重刷一遍（那等于把设备刷第二次），而 :data:`_STEP_ENTRY`
        # 把它映射到 ``upload`` 正是为了"别跳步"的兜底。这里按自动回滚开关直接分流
        # （见 :meth:`_settle_upgrade_failure`）—— 那条出口是它的**唯一**合法归宿。
        if task.state is TaskFsmState.UPGRADE_FAILED:
            return self._settle_upgrade_failure(task)
        remaining = self._FORWARD_STEPS[self._FORWARD_STEPS.index(self._resume_step(task.state)) :]
        if "connect" in remaining:
            task = self._connect(task)
            if task.state in TERMINAL_TASK_STATES:
                return task
        if "discover" in remaining:
            task = self._discover(task)
            if task.state in TERMINAL_TASK_STATES:
                return task
        if "match" in remaining:
            task = self._match(task)
            if task.state in TERMINAL_TASK_STATES:
                return task
        if "plan_guard" in remaining:
            task = self._plan_guard(task)
            if task.state in TERMINAL_TASK_STATES:
                return task
        if "preflight" in remaining:
            task = self._preflight(task)
            if task.state in TERMINAL_TASK_STATES:
                return task
        if "lock" in remaining:
            task = self._acquire_device_lock(task)
            if task.state in TERMINAL_TASK_STATES:
                return task
        if "backup" in remaining:
            task = self._backup(task)
            if task.state in TERMINAL_TASK_STATES:
                return task

        # dry-run：到此为止（§21）。设备未被写操作触碰，落 ``BLOCKED``
        # （语义见 :meth:`_settle_dry_run`）。刻意在 :meth:`_backup` **之后**
        # 收束：dry-run 的分界点是 Backup（§21），只读快照正是演练的价值所在，
        # 而一旦进入 ``_upload_and_verify`` 就再也回不到 ``BLOCKED``
        # （``UPLOADING`` 的合法出边只有 ``ABORTED`` / ``UPLOAD_VERIFY``）。
        if self._job.is_dry_run:
            return self._settle_dry_run(task)

        task = self._upload_and_verify(task)
        if task.state in TERMINAL_TASK_STATES:
            return task
        task = self._upgrade(task)
        if task.state in TERMINAL_TASK_STATES:
            return task
        # flash 失败的唯一出口：``_upgrade`` / ``_fail_post_flash`` 落 ``UPGRADE_FAILED``
        # （非终态，故上面的终态判断拦不住它）。它**只能**去 ``ROLLBACK_DECISION``
        # 或 ``FAILED`` —— 转移表里没有别的出边。少了这一步，任务会带着
        # ``UPGRADE_FAILED`` 往下走到 ``_reboot_decision``/``_verify``，抛
        # ``IllegalStateTransition`` 穿透 ``ThreadPoolExecutor.map``：**整批主机一起
        # 中断、不产出报告，而那张刚刷坏的卡连一次回滚都没试过**。
        # 走哪条出边由**自动回滚是否开启**决定（见 :meth:`_settle_upgrade_failure`）。
        if task.state is TaskFsmState.UPGRADE_FAILED:
            return self._settle_upgrade_failure(task)
        task = self._reboot_decision(task)
        if task.state in TERMINAL_TASK_STATES:
            return task
        # ``_reboot_decision`` 只**分流**，真正干活的是下面两个子流程：
        #   REBOOT_RISK_CONFIRM（需重启）→ 采风险因子 → reboot → 等回环 → 重连
        #                               → DEVICE_PRESENCE_PROBE → VERIFYING
        #   DEVICE_PRESENCE_PROBE（无需重启）→ 探测设备在否 → VERIFYING
        # 少了这一步，需要重启激活的固件会停在 ``REBOOT_RISK_CONFIRM``，而
        # ``_verify`` 只能落 ``VERIFYING`` —— 转移表里没有这条边，直接抛
        # ``IllegalStateTransition``；同时**重启根本没下发**，新固件永不激活。
        if task.state is TaskFsmState.REBOOT_RISK_CONFIRM:
            task = self._reboot_subflow(task)
            if task.state in TERMINAL_TASK_STATES:
                return task
        # ``REBOOT_PENDING``：**本 run 到此为止**，把控制权交回编排层。
        # 需要走主机级统一重启（操作员选「是」）时，重启发生在该主机**全部设备**
        # 收口之后，不是在这里 —— 在这里就地重启会打断同机其他正在刷写/上传的设备。
        # 若因崩溃/断点恢复再次以本态进入，绝不能落回 ``upload`` 重跑 flash，
        # 故在此直接返回挂起态（重启 + 收尾由编排层的 :meth:`run_host_reboot` 完成）。
        if task.state is TaskFsmState.REBOOT_PENDING:
            return task
        if task.state is TaskFsmState.DEVICE_PRESENCE_PROBE:
            task = self._presence_probe(task)
            if task.state in TERMINAL_TASK_STATES:
                return task
        task = self._verify(task)
        if task.state in TERMINAL_TASK_STATES:
            return task
        # ``_verify`` 失败时落 ``UPGRADE_FAILED``（非终态），此处继续进回滚链路
        # （回滚关闭时直接落 ``FAILED``，见 :meth:`_settle_upgrade_failure`）
        return self._settle_upgrade_failure(task)

    def settle_crash(self, task: UpgradeTask, exc: BaseException) -> UpgradeTask:
        """公开的崩溃收口入口（收口逻辑在 :meth:`_settle_crash`）。

        编排层在 ``run()`` 之外重启机组时会直接调它 —— 那条链路没有 ``run()`` 那层
        ``try/except``，异常若不在这里收口，挂起中的 Task 就永远落不了 ``final_state``。
        """
        return self._settle_crash(task, exc)

    def _settle_crash(self, task: UpgradeTask, exc: BaseException) -> UpgradeTask:
        """最后一道闸门：未预期异常必须把 Task 沿**逐跳合法**的路径送到终态。

        收口口径（每一步仍过 FSM 校验，不为了收尾而放宽 §14）：

        * 起点取**库里当前态**而非内存态（硬约束 10：崩溃时最先失信的正是内存）；
          读不到库则退回调用方传入的状态尽力收口；
        * 出口由 :func:`crash_convergence_path` 从转移表推导，**拒绝** ``SUCCESS`` /
          ``ROLLBACK_SUCCESS``：主控异常不等于"刷成功了"；
        * flash 前收在 ``ABORTED``（约束 5：不得为了收尾再去刷设备）；flash 后收在
          ``FAILED`` 这类"待人工核对"的终态，**不自动进回滚链路** —— 此刻设备真实版本
          未知，凭一个异常再下发一次 flash 是拿硬件赌；
        * 异常类型/消息/栈尾经 ``redact`` 写进事件与终态 ``error_message``，归因不因收口丢失；
        * 收口路径都找不到（表缺陷）或收口自己写不下去（库不可写）则**原样上抛** ——
          宁可崩得明白，不假装已闭环。

        已经终态时只留痕不推进（``ABORTED → ABORTED`` 属自环，转移表一律拒绝）。
        """
        import traceback

        detail = " ".join(f"{type(exc).__name__}: {exc}".split())
        tb = exc.__traceback__
        frames = traceback.format_tb(tb)[-3:] if tb is not None else []
        tail = " <- ".join(frame.strip() for frame in frames)
        suffix = f"（栈尾：{tail}）" if tail else ""
        message = redact(f"主控异常收口：{detail}{suffix}")

        current = task
        if self._repo is not None:
            try:
                persisted = self._repo.get_task(self._job.job_id, task.task_id)
            except Exception:
                persisted = None
            if persisted is not None:
                current = persisted

        if current.state in TERMINAL_TASK_STATES:
            self._emit(
                current,
                TaskEventName.STATE_TRANSITION,
                message=f"{message}（已在终态，仅留痕）",
            )
            return current

        path = crash_convergence_path(current.state)
        if not path:
            self._emit(
                current,
                TaskEventName.STATE_TRANSITION,
                message=f"{message}（转移表从 {current.state.value} 无合法终态出口，须人工闭环）",
            )
            raise exc

        for index, hop in enumerate(path, start=1):
            note = message if index == len(path) else f"{message}（收口途经 {hop.value}）"
            current = self._transition(current, to_state=hop, message=note)
        return current

    # ==================================================================
    # 前段（FLASH_BOUNDARY 之前：失败一律 ABORTED / BLOCKED，不回滚）
    # ==================================================================
    def _connect(self, task: UpgradeTask) -> UpgradeTask:
        """``PENDING → CONNECTING → (DISCOVERING | FAILED_CONNECT)``。

        **阶段在这里显式置为 ``CONNECT``**：本步除了建 SSH，还会在
        :meth:`_ensure_ssh` 里构造 Adapter 并做一次"产品表 flash 命令自证"
        （``flash_command_rejected`` → ``_override_candidates``），
        那会真的下发 ``test -x <dist>/<tool>`` 与 ``command -v <tool>``。
        不置阶段的话它们会顶着默认值被记成「状态」（V1.13 现场反馈）。
        """
        self._stage = TaskStage.CONNECT
        task = self._transition(task, to_state=TaskFsmState.CONNECTING, message="开始连接主机")
        connected = self._ensure_ssh()
        if not connected.is_success:
            return self._transition(
                task,
                to_state=TaskFsmState.FAILED_CONNECT,
                message=f"SSH 连接失败：{connected.message}",
                error_code=connected.error_code or ErrorCode.SSH_CONNECT_FAILED,
            )
        self._emit(task, TaskEventName.CONNECTED, message=f"已连接 {self._host.id}")
        return self._transition(task, to_state=TaskFsmState.DISCOVERING, message="连接建立")

    def _discovery_scope(self) -> tuple[tuple[DeviceType, ...] | None, tuple[str, ...] | None]:
        """本次发现该收窄到哪些**设备类型**与 **Adapter**（收不了窄就 ``(None, None)`` = 全量）。

        口径只有一个来源：**本 Task 这台设备自己的** ``device_type`` 与 ``adapter``
        （来自计划条目 / 设备快照）。执行一台已知设备时，把 NIC / IB / 别的厂商
        Adapter 全探一遍是纯浪费 —— 每多探一类就多一轮厂商 CLI 往返，而未命中在日志里
        留下的是「退出码 1 / ⚠ 失败原因」，看着像故障（现场反馈：一台只插 Broadcom 卡
        的机器，一次升级里被探了 Linkdata 的 ``ps3cli`` **三次**、还有 ``sxecli`` /
        ``nvmupdate64e`` / ``shcacli``，全部退出码 127）。

        两个都必须能给出来才收窄：只给类型时，HBA 下有两个厂商实现
        （Broadcom / Linkdata），照样会去探本机根本没有的那一个。

        **``PciFallback`` 一律不收窄**：它不是真 Adapter，而"只有 lspci 只读发现"
        正说明这台机器需要靠 lspci 兜底去找设备，收窄会把兜底也挡掉。
        """
        device = self._live_device or self._device
        adapter = str(getattr(device, "adapter", "") or "").strip()
        if not adapter or adapter == _PCI_FALLBACK_ADAPTER:
            return None, None
        try:
            device_type = DeviceType(str(getattr(device, "device_type", "") or ""))
        except ValueError:
            return None, None
        return (device_type,), (adapter,)

    def _run_discovery(self) -> AdapterResult:
        """按收窄范围跑一次发现；**收窄把目标设备筛掉时回退全量**再跑一次。

        为什么要回退：收窄的输入是计划期快照，而快照可能过期（型号/适配器被改过、
        设备换槽位、``adapter`` 字段是旧版本写的）。若收窄直接判"未发现本设备"，
        一次本来能成功的升级会以 ``FAILED_DISCOVERY/ABORTED`` 收场 —— 多探一轮的代价
        远小于误判。判据复用 :func:`_match_live_device`（与随后的定位同一口径），
        而不是比 ``device_id`` 字符串。
        """
        from ...core.discovery.engine import DiscoveryEngine

        device_types, adapter_names = self._discovery_scope()

        def _engine(*, narrow: bool) -> object:
            return DiscoveryEngine(
                host=self._host,
                settings=self._settings,
                device_types=device_types if narrow else None,
                adapter_names=adapter_names if narrow else None,
                on_command=self._note_remote,
            )

        found = _engine(narrow=True).discover()
        if (device_types, adapter_names) == (None, None) or not found.is_success:
            return found
        devices = list(found.payload.get("devices", []))
        if _match_live_device(self._live_device or self._device, devices) is not None:
            return found
        # 留痕由调用方落事件（这里拿不到 task，见 ``self._discovery_note``）。
        self._discovery_note = (
            "按本设备的 Adapter 收窄后发现结果里没有它（计划快照可能已过期），已回退为全量发现"
        )
        return _engine(narrow=False).discover()

    def _discover(self, task: UpgradeTask) -> UpgradeTask:
        """``DISCOVERING``：发现 → 定位本设备。

        发现范围按本设备的 Adapter 收窄（见 :meth:`_discovery_scope`），收窄后仍找不到
        本设备时自动回退全量（见 :meth:`_run_discovery`）。

        设备未发现 → ``FAILED_DISCOVERY``（属 pre-flash，终态 ``ABORTED``，**不回滚**）。
        """
        self._stage = TaskStage.DISCOVERY
        self._discovery_note = None
        found = self._run_discovery()
        if self._discovery_note:
            task = self._emit(task, TaskEventName.STATE_TRANSITION, message=self._discovery_note)
        if not found.is_success:
            return self._transition(
                task,
                to_state=TaskFsmState.FAILED_DISCOVERY,
                message=f"发现失败：{found.message}",
                error_code=found.error_code or ErrorCode.DEVICE_NOT_FOUND,
                event=TaskEventName.DISCOVERY_FINISHED,
            )
        devices: list[Device] = list(found.payload.get("devices", []))
        live = _match_live_device(self._device, devices)
        if live is None:
            return self._transition(
                task,
                to_state=TaskFsmState.FAILED_DISCOVERY,
                message=(
                    f"本次发现未包含计划里的设备（device_id={self._device.device_id}，"
                    f"BDF={self._device.pci_address or '—'}）——卡可能已拔出或换到别的槽位"
                ),
                error_code=ErrorCode.DEVICE_NOT_FOUND,
                event=TaskEventName.DISCOVERY_FINISHED,
            )
        self._live_device = live
        if self._repo is not None:
            self._repo.upsert_devices([live])
        self._bind_device_labels(live)
        self._emit(
            task,
            TaskEventName.DISCOVERY_FINISHED,
            message=f"发现 {live.display_label()}，版本 {live.firmware_version or 'unknown'}",
        )
        return self._transition(
            task,
            to_state=TaskFsmState.MATCHING,
            message="发现完成",
            # 用实测值覆盖 Task 快照（断点恢复不得依赖过期快照）
            device_update=live,
        )

    def _bind_device_labels(self, live: Device) -> None:
        """把本设备的型号/BDF/cIndex 灌进 :class:`Layout`，让产物目录名认得人（§19.1）。

        **必须在发现之后**：目录名要用的三个字段（型号、BDF、``controller_index_raw``）
        都是发现期的实测值 —— 计划期快照里既没有型号也没有 cIndex。
        在发现之前落盘的是 ``discovery.log`` 里"探测工具"那几条，
        那时目录还只能是纯 ``device_id``；发现一完成，``preflight/backup/upload/...``
        就都落到人读目录里了。

        **只影响目录名，不影响任何键**：身份仍是 ``device_id``
        （``device_dir_segment`` 把它原样放在最后一段），路径安全校验也照旧先跑。
        """
        if self._layout is None:
            return
        device_id = live.device_id or ""
        if not device_id:
            return
        self._layout = self._layout.with_device_labels([live])

    def _plan_locked_firmware_id(self, task: UpgradeTask) -> str | None:
        """计划里点名的目标固件 id（``firmware_id``）；没有点名返回 ``None``。

        两个来源同源：Task 快照由 ``build_tasks_from_plan`` 从计划条目抄入，
        ``self._entry`` 是编排层 ``JobOrchestrator._make_runner`` 交给 Runner 的
        同一份条目。取不到时**不得猜测** —— 调用方退回全库级联匹配（§2.2）。

        **按 ``components`` 取固件主体**而不是单值派生视图：CPLD + 固件同升的
        Task / 条目上 ``task.firmware_id`` 是**报错**而不是 ``None``，``getattr(..., None)``
        兜不住一个会抛异常的 property —— 同升计划走到 ``MATCHING`` 的第一步就崩
        （2026-10-16 实测）。这里绑定的是单值 ``self._manifest``（主体那一份），
        逐组件的包由 ``_resolve_component_manifests`` 各自解析，不受影响
        （§5.1「``_ensure_manifest`` / ``_plan_locked_firmware_id`` 按组件解析锁定的包」）。
        """
        for source in (task, self._entry):
            if source is None:
                continue
            subject = firmware_subject(getattr(source, "components", ()))
            if subject is not None:
                if subject.manifest_id:
                    return str(subject.manifest_id)
                continue
            # 历史 0 组件行：单值视图此时不会抛，逐字沿用旧口径。
            locked = getattr(source, "firmware_id", None)
            if locked:
                return str(locked)
        return None

    def _match(self, task: UpgradeTask) -> UpgradeTask:
        """``MATCHING``：按 §2.2 优先级匹配 Manifest，四态分流。

        **计划优先原则**：计划条目点名的 ``firmware_id``（GUI 第 2 步用户选定的
        目标版本）先于全库级联 —— 只校验"锁定的这份 Manifest 是否仍服务这台设备"，
        不把仓库里同型号的其它版本拉进竞争。否则同一款卡入库两个版本时（两份
        ``identity`` 彼此相同），全库匹配必然多命中，任务在刷写前就被
        ``AMBIGUOUS_FIRMWARE_MATCH`` 拦死 —— 而用户早已点名了要刷哪一版
        （2026-09-28 现场：9560-8i 的 52.37.0 与 52.38 并存）。

        没有点名（无计划的直连路径）时判据不变：全库级联，多命中即阻断 ——
        §2.2"歧义即阻断"约束的是**替用户做决定**；计划已经替用户做过的决定，
        不该被仓库里多出的旧版本推翻。
        """
        live = self._live_device or self._device
        manifests = self._load_manifests()
        from ...core.matcher.matcher import Matcher, MatchOutcome

        locked = self._plan_locked_firmware_id(task)
        if locked is not None:
            return self._match_plan_locked(task, live=live, manifests=manifests, locked=locked)

        result = Matcher(manifests).match(live)
        if result.outcome is MatchOutcome.UNSUPPORTED:
            return self._transition(
                task,
                to_state=TaskFsmState.UNSUPPORTED,
                message=result.reason or "V1.0 无对应 Adapter，仅只读发现",
                error_code=ErrorCode.UNSUPPORTED_DEVICE,
                event=TaskEventName.MATCH_FINISHED,
            )
        if result.outcome is MatchOutcome.ZERO:
            return self._transition(
                task,
                to_state=TaskFsmState.NO_MATCH,
                message=result.reason or "仓库中无匹配 Manifest",
                error_code=ErrorCode.NO_FIRMWARE_MATCH,
                event=TaskEventName.MATCH_FINISHED,
            )
        if result.outcome is MatchOutcome.AMBIGUOUS:
            return self._transition(
                task,
                to_state=TaskFsmState.BLOCKED,
                message=result.reason or "命中多个 Manifest，禁止自动选取",
                error_code=ErrorCode.AMBIGUOUS_FIRMWARE_MATCH,
                event=TaskEventName.MATCH_FINISHED,
            )
        manifest = result.manifest
        self._manifest = manifest
        self._emit(
            task,
            TaskEventName.MATCH_FINISHED,
            message=f"唯一命中 Manifest {manifest.id if manifest else '?'}",
        )
        return self._transition(
            task,
            to_state=TaskFsmState.PLAN_GUARD,
            message="匹配完成",
            payload={"target_version": manifest.target_version} if manifest else None,
        )

    def _match_plan_locked(
        self,
        task: UpgradeTask,
        *,
        live: Device,
        manifests: tuple[FirmwareManifest, ...],
        locked: str,
    ) -> UpgradeTask:
        """计划锁定分支（见 :meth:`_match` 的「计划优先原则」）。

        三条失败出口全部 **fail-closed** 且**绝不改选**：

        * 实测设备没有可刷写 Adapter → ``UNSUPPORTED``（与全库匹配同判据同文案）；
        * 锁定的 Manifest 已不在仓库 → ``NO_MATCH`` / ``NO_FIRMWARE_MATCH``；
        * 锁定的 Manifest 与实测设备身份不符 → ``NO_MATCH`` / ``NO_FIRMWARE_MATCH``。

        放行的那一条仍要过 :meth:`_plan_guard` 的 §11.3 五项一致性校验
        （身份、当前版本、仓库哈希），此后 Preflight 还有 ``_check_unambiguous``
        比对 ``entry.firmware_id`` 与实测解析结果 —— 计划优先**不减少**任何一道
        校验，只是把"选哪一版"从全库歧义裁决改成尊重计划。
        """
        from ...core.matcher.matcher import Matcher

        unsupported = Matcher.unsupported_reason(live)
        if unsupported is not None:
            return self._transition(
                task,
                to_state=TaskFsmState.UNSUPPORTED,
                message=unsupported,
                error_code=ErrorCode.UNSUPPORTED_DEVICE,
                event=TaskEventName.MATCH_FINISHED,
            )

        manifest = next((item for item in manifests if item.id == locked), None)
        if manifest is None:
            return self._transition(
                task,
                to_state=TaskFsmState.NO_MATCH,
                message=(
                    f"计划锁定的固件包 {locked} 不在仓库（被删除 / 换包？）："
                    "禁止改刷其它版本，请恢复该包或重新生成计划（§11.3）"
                ),
                error_code=ErrorCode.NO_FIRMWARE_MATCH,
                event=TaskEventName.MATCH_FINISHED,
            )
        if not Matcher.manifest_matches_device(manifest, live):
            return self._transition(
                task,
                to_state=TaskFsmState.NO_MATCH,
                message=(
                    f"计划锁定的固件包 {locked} 与实测设备不符"
                    "（型号 / 设备类型 / PCI 身份冲突）：禁止改选其它固件，"
                    "请人工核对后重新生成计划（§2.2）"
                ),
                error_code=ErrorCode.NO_FIRMWARE_MATCH,
                event=TaskEventName.MATCH_FINISHED,
            )

        self._manifest = manifest
        self._emit(
            task,
            TaskEventName.MATCH_FINISHED,
            message=f"计划锁定 Manifest {manifest.id}（{manifest.target_version}）",
        )
        return self._transition(
            task,
            to_state=TaskFsmState.PLAN_GUARD,
            message="匹配完成（计划锁定版本）",
            payload={"target_version": manifest.target_version},
        )

    def _plan_guard(self, task: UpgradeTask) -> UpgradeTask:
        """§11.3 五项一致性校验；不符 → ``STALE_PLAN``。

        前置条件：调用时 Task 已由 :meth:`_match` 推进到 ``PLAN_GUARD``
        （``MATCHING → PLAN_GUARD``）。本方法负责 ``PLAN_GUARD → {PREFLIGHT | STALE_PLAN}``。
        """
        from ...core.planner.consistency import PlanConsistencyCheck

        if task.state is TaskFsmState.MATCHING:
            # 独立调用（单测 / 恢复重放）时补齐前置转移；正常主链路已由 _match 完成。
            task = self._transition(
                task, to_state=TaskFsmState.PLAN_GUARD, message="进入计划一致性关卡"
            )
        live = self._live_device or self._device
        manifest = self._manifest
        entry = self._entry

        problems: list[str] = []
        if entry is not None:
            checker = PlanConsistencyCheck(
                firmware_repo_hash=self._job.plan_repo_hash or "",
                snapshot_hash=self._job.plan_snapshot_hash or "",
            )
            # ④ 逐组件：每个锁定了包的组件各要一份"仓库里该组件包的实际文件哈希"。
            # 解析不出的组件**不给值**（映射里没有它），由 checker 按 fail-closed 报出 ——
            # 绝不退回"拿主体的哈希顶替"，那正是错位判据（2026-10-16）。
            violations = checker.verify(
                entry,
                live_device=live,
                repo_manifest=manifest,
                repo_file_sha256_by_component={
                    component: self._repo_file_sha256(item)
                    for component, item in self._resolve_component_manifests(task)
                },
            )
            problems = [item.detail for item in violations]
        else:
            # 非计划驱动：仍须校验"仓库锁定的哈希 == 计划期快照"，无计划则只校验本设备。
            # 快照**逐组件**取（组件化升级，2026-10-16）：单值 task.firmware_sha256 在多组件
            # Task 上是报错，且它只描述固件主体 —— 拿它去比 CPLD 的 Manifest，就是用另一个
            # 组件的哈希判这个组件的新鲜度；而只查主体那一份，会让 CPLD 包被换**静默漏过**。
            targets = self._resolve_component_manifests(task)
            if not targets and manifest is not None:
                # 组件解析不出来（仓库不可读 / Task 与条目都没带组件信息）：仍按已绑定的
                # 那一份校验 —— 这是组件化之前的行为，不能因为"解析失败"反而少查一道。
                targets = ((manifest.component, manifest),)
            for component, item in targets:
                repo_sha = self._repo_file_sha256(item)
                snapshot_sha = component_snapshot_sha256(task, item)
                if (
                    repo_sha is not None
                    and snapshot_sha
                    and repo_sha.lower() != snapshot_sha.lower()
                ):
                    where = "" if len(targets) == 1 else f"（{_component_label(component)}）"
                    problems.append(
                        f"仓库固件哈希已变{where}：Task 快照={snapshot_sha} 实测={repo_sha}"
                    )

        if problems:
            return self._transition(
                task,
                to_state=TaskFsmState.STALE_PLAN,
                message="计划一致性校验失败：" + "；".join(problems),
                error_code=ErrorCode.STALE_PLAN,
                event=TaskEventName.PLAN_GUARD_RESULT,
            )
        self._emit(task, TaskEventName.PLAN_GUARD_RESULT, message="计划一致性五项校验通过")
        return self._transition(
            task,
            to_state=TaskFsmState.PREFLIGHT,
            message="计划校验通过",
            payload={
                "firmware_id": manifest.id if manifest else None,
                "firmware_sha256": manifest.firmware.sha256 if manifest else None,
                "target_version": manifest.target_version if manifest else None,
            },
        )

    def _preflight(self, task: UpgradeTask) -> UpgradeTask:
        """``PREFLIGHT``：§17.1 全量预检；硬阻断 → ``BLOCKED``，软阻断未覆盖 → ``BLOCKED``。

        **必须置 :data:`TaskStage.PREFLIGHT`**：预检下发的全是**只读**命令
        （``lspci -nnD`` 看卡在不在、厂商 CLI 读控制器状态），而 ``_stage`` 到此为止
        还停留在上一步的 ``DISCOVERY`` —— 于是界面上出现「扫描设备 · lspci -nnD」
        和「扫描设备 · storcli64 /c0 show all」，与"预检"这一步对不上号
        （与 ``PRE_FLASH`` / ``PRESENCE`` 同一类阶段归属问题，V1.13 现场反馈）。
        """
        self._stage = TaskStage.PREFLIGHT
        live = self._live_device or self._device
        manifest = self._manifest
        if manifest is None:
            return self._transition(
                task,
                to_state=TaskFsmState.BLOCKED,
                message="未取得匹配 Manifest，无法执行预检（fail-closed）",
                error_code=ErrorCode.NO_FIRMWARE_MATCH,
                event=TaskEventName.PREFLIGHT_RESULT,
            )

        entry = self._entry or self._synthesize_entry(task, live, manifest)
        forced = self._forced_codes(live.device_id or "")
        # 逐组件解析锁定的包（同升时两份）—— 只把主体那一份交给预检，会让 CPLD 那份
        # 包的缺失 / 换包静默漏过（2026-10-16）。
        targets = tuple(item for _, item in self._resolve_component_manifests(task))
        if not targets:
            targets = (manifest,)
        engine = self._build_preflight_engine(targets)
        report = engine.run_upgrade_preflight(
            host=self._host,
            device=live,
            task=task,
            entry=entry,
            firmware=manifest,
            firmware_manifests=targets,
            forced_codes=forced,
        )
        return self._apply_preflight_report(task, report, forced)

    def _forced_codes(self, device_id: str) -> frozenset[ErrorCode]:
        """本设备上被 ``--force`` 放行的软阻断错误码。

        **唯一来源是 ``job.force_overrides``**（由 ``prepare_job`` 在**执行前**登记）。
        单独抽成方法是为了让"执行期从哪读 force"只有一个答案 —— 之前只在这一处
        内联，另一处（``_apply_preflight_report`` 的留痕）读的是同一个字段，
        而真正的写入点在 ``finalize_job``（执行**之后**），于是两边都读不到东西。
        """
        return frozenset(
            override.error_code for override in self._job.device_force_overrides(device_id)
        )

    def _acquire_device_lock(self, task: UpgradeTask) -> UpgradeTask:
        """§16.1 目标机侧设备锁 —— ``LOCK_HELD`` 属硬阻断，**不接受** ``--force``（约束 8）。

        **本方法（连同 :meth:`_steal_lock` / :meth:`_release_lock` /
        :meth:`_lock_dir_age_seconds`）是全仓唯一的锁实现**；曾经并存的
        ``transport/device_lock.py:DeviceLockManager`` 已删除 —— 它与这里各写一套取锁
        脚本，正是"同一个事实两套实现"的隐患。

        设计要点（§16.1，原 ``device_lock.py`` 模块 docstring 的要点并到这里，
        免得后人只读其一）：

        1. **锁建在目标主机上**，不是主控本地 DB —— §17.1 的"冲突任务"只查主控
           SQLite，两位运维各自的主控互不可见，会同时刷同一张卡（砖卡，不可逆）。
           位置 ``/run/lock/fwmanager/<host_id>/<device_id>.lock``，``mkdir`` 天然原子。
        2. **粒度到 ``device_id``**（不是主机级）；主机内并行度由
           ``max_devices_per_host`` 控制，不因锁而损失吞吐。
        3. **续租**：取锁成功后由 :meth:`_start_lock_heartbeat` 拉起后台线程，
           按 ``lock.heartbeat_interval``（默认 30s）刷新 ``owner.meta`` 的
           ``heartbeat_at``（:meth:`_touch_lock_heartbeat`），:meth:`_release_lock` /
           :meth:`_close_transport` 负责停线程。此前 ``heartbeat_at`` 只写一次而
           ``lock.ttl`` 默认 60s，一次 flash 就超过它 —— :meth:`_lock_is_stale`
           会把**健康**的锁判成陈旧，另一主控可直接抢占、双方同时刷同一张卡。
           续租写回的是同一份 meta（先写临时文件再原子 ``mv``），且写前核对
           ``nonce``：锁已被接管时一个字节都不动。
        4. **释放**：Task 终态（含 ABORTED / ROLLBACK_* / 异常退出）必须释放，见
           :meth:`_release_lock`；主控崩溃由 TTL 兜底。
        5. **禁止绕过（约束 8）**：``--force`` **不得**用于跳过取锁，一律
           ``BLOCKED(LOCK_HELD)``。
        """
        #: 取锁这一步（``mkdir`` 原子判定 + 写 ``owner.meta``）必须归 ``LOCK``，
        #: 不能顶着上一步的 ``PREFLIGHT`` —— 见 :data:`TaskStage.LOCK`。
        self._stage = TaskStage.LOCK
        # 取锁前先定 nonce 与锁路径：**锁路径在取锁时固化**，此后 release/续租都复用
        # 它（见 :meth:`_lock_path`）。发现阶段会把 ``_live_device`` 换成"带 serial 的
        # device_id"，释放时现算就会指向另一条路径，把真锁 Leak 在目标机上。
        if not self._lock_nonce:
            import uuid

            self._lock_nonce = uuid.uuid4().hex
        if not self._lock_dir_path:
            self._lock_dir_path = self._lock_dir()
        if not self._lock_acquired_at:
            from datetime import datetime, timezone

            self._lock_acquired_at = datetime.now(timezone.utc).isoformat()
        executor = self._executor
        if executor is None:
            return self._transition(
                task,
                to_state=TaskFsmState.BLOCKED,
                message="未建立执行通道，无法获取设备锁",
                error_code=ErrorCode.LOCK_HELD,
            )
        lock_dir = self._lock_dir_path
        meta_path = self._lock_dir_meta_path(lock_dir)
        parent_dir = lock_dir.rsplit("/", 1)[0] or "/"
        import shlex

        marker = self._lock_marker()
        # 先确保目标机侧的宿主锁目录链存在（``mkdir -p`` 幂等，不损害原子性），再用
        # **不带 -p** 的 ``mkdir`` 建叶子目录作为原子获取点：叶子不存在则创建成功即持有，
        # 已存在则返回非 0（§16.1 第 2 条）。
        # 为什么必须先建父目录：不带 -p 的 ``mkdir {leaf}`` 在父目录缺失时会因 ENOENT
        # 失败，而本方法把"mkdir 失败"一律读作"他人持锁"，于是首次升级（锁根从没建过）
        # 会被误判成 LOCK_HELD（持有者 unknown/unknown），且因 meta 为空永远无法自愈。
        #
        # 写 meta 与打标记必须同属**成功分支**：``mkdir`` 成功、写 meta 失败（``printf``
        # 被信号打断等）时若仍然 echo 出 marker，调用方会以为持有了一把**没有主人**的锁，
        # 而它的目录是刚刚才建的，要等过一个心跳周期才会被
        # :meth:`_orphan_lock_is_reclaimable` 判为可回收。
        acquire = (
            f"mkdir -p {shlex.quote(parent_dir)} 2>/dev/null; "
            f"if mkdir {shlex.quote(lock_dir)} 2>/dev/null; then "
            f"if printf '%s\\n' {shlex.quote(self._lock_meta_text())} > {shlex.quote(meta_path)}; "
            f"then echo {marker}; "
            f"else rmdir {shlex.quote(lock_dir)} 2>/dev/null; echo __FW_LOCK_WRITE_FAILED__; fi; "
            f"else cat {shlex.quote(meta_path)} 2>/dev/null; fi"
        )
        result = executor.run(f"{self._executor_prefix()}bash -c {shlex.quote(acquire)}")
        if result.ok and marker in result.stdout:
            if not self._verify_lock_ownership():
                # ``mkdir`` 成功、marker 也回来了，但回读的 meta 不是我们的 nonce ——
                # 锁在毫秒窗口里被另一主控搬走并接管了。宁可 BLOCKED，也不认领一把
                # 可能属于别人的锁（§16.1 第 6 条：LOCK_HELD 不接受 --force）。
                return self._transition(
                    task,
                    to_state=TaskFsmState.BLOCKED,
                    message=(
                        f"设备锁 {lock_dir} 写入后回读核对失败（nonce 不匹配），"
                        "疑似同一时刻有另一主控接管；按 LOCK_HELD 保守处理，"
                        "请先确认该设备是否正被其它主控升级"
                    ),
                    error_code=ErrorCode.LOCK_HELD,
                )
            self._lock_acquired = True
            self._start_lock_heartbeat()
            self._emit(
                task,
                TaskEventName.LOCK_ACQUIRED,
                message=f"已获取设备锁 {lock_dir}",
            )
            return self._transition(task, to_state=TaskFsmState.BACKUP, message="设备锁已获取")
        if "__FW_LOCK_WRITE_FAILED__" in (result.stdout or ""):
            # 目录已回滚删除，没有留下孤儿锁；如实报告原因而不是伪装成"别人占着"。
            return self._transition(
                task,
                to_state=TaskFsmState.BLOCKED,
                message=(
                    f"设备锁目录已建立但 owner.meta 写入失败（{meta_path}，"
                    f"通常是目标机磁盘满或无写权限）。锁目录已删除，未留下孤儿锁。"
                ),
                error_code=ErrorCode.LOCK_HELD,
            )

        # 获取失败：区分"陈旧锁可抢占"与"他人持有"。
        meta = self._read_lock_meta()
        stale = self._lock_is_stale(meta)
        # 目录年龄**只探一次**，两个阈值（TTL / 一个心跳周期）共用同一个读数。
        #
        # 为什么必须共用：此前 ``_lock_dir_is_old`` 与 ``_orphan_lock_is_reclaimable``
        # 各自拼了一份**同样的** bash 探测脚本（只有阈值不同）。两份脚本一旦有一处
        # 改了格式（比如把 ``stat -c %Y`` 换成 ``stat -c %Y --``），另一处不会跟着改，
        # 症状是\"陈旧锁有时能抢、有时抢不动\"—— 这类\"同一个事实两个实现\"正是本仓库
        # 反复出问题的地方（参见 :meth:`_read_lock_meta` 的说明）。
        lock_age = self._lock_dir_age_seconds(lock_dir)
        if not stale and not meta:
            stale = self._age_reaches(lock_age, self._settings.lock.ttl) or self._age_reaches(
                lock_age, max(int(self._settings.lock.heartbeat_interval), 1)
            )
        if stale:
            stolen = self._steal_lock(lock_dir, meta_path)
            if stolen:
                self._lock_acquired = True
                self._start_lock_heartbeat()
                self._emit(
                    task,
                    TaskEventName.LOCK_STOLEN,
                    message=f"抢占陈旧锁（心跳/目录超 TTL）：{meta.get('job_id', '?')} / {meta.get('task_id', '?')}",
                )
                return self._transition(
                    task, to_state=TaskFsmState.BACKUP, message="已抢占陈旧设备锁"
                )
        # 负年龄 = 目标机的 ``stat`` mtime 比它的 ``date`` 还新，也就是**目标机时钟被
        # 回拨过**（无 RTC 电池的机器重启后常见）。这时"目录年龄"这个判据整体失效，
        # 锁**永远不会自愈** —— 挡在这里的设备会一直被 LOCK_HELD 挡住，而现场看到的
        # 只是一句"被 unknown/unknown 占用"。必须把这条诊断写进阻断文案：
        # 它是唯一能解释"为什么等了半小时还抢不动"的线索。
        skew_note = lock_clock_skew_note(lock_age, lock_dir)
        return self._transition(
            task,
            to_state=TaskFsmState.BLOCKED,
            message=(
                f"设备锁被占用（{lock_dir}）；持有者："
                f"{meta.get('job_id', 'unknown')}/{meta.get('task_id', 'unknown')}。"
                "LOCK_HELD 属硬阻断，--force 不可覆盖（§16.1 第 6 条）"
                f"{skew_note}"
            ),
            error_code=ErrorCode.LOCK_HELD,
        )

    def _backup(self, task: UpgradeTask) -> UpgradeTask:
        """``BACKUP``：采集状态/配置快照；失败 → ``BLOCKED(BACKUP_FAILED)``（无快照禁刷）。"""
        self._stage = TaskStage.BACKUP
        live = self._live_device or self._device
        manager = self._build_backup_manager()
        captured = manager.capture(
            job_id=self._job.job_id, host=self._host, device=live, task_id=task.task_id
        )
        if not captured.is_success:
            return self._transition(
                task,
                to_state=TaskFsmState.BLOCKED,
                message=f"备份失败：{captured.message}",
                error_code=captured.error_code or ErrorCode.BACKUP_FAILED,
            )
        backup_dir = (
            captured.payload.get("backup_dir")
            or str(
                self._layout.device_backup_dir(
                    self._job.job_id, self._host.id, live.device_id or ""
                )
            )
            if self._layout is not None
            else None
        )
        self._emit(
            task,
            TaskEventName.BACKUP_FINISHED,
            message=captured.message,
        )
        return self._transition(
            task,
            to_state=TaskFsmState.UPLOADING,
            message="备份完成",
            task_updates={"backup_path": str(backup_dir) if backup_dir else None},
        )

    def _upload_and_verify(self, task: UpgradeTask) -> UpgradeTask:
        """``UPLOADING → UPLOAD_VERIFY → FLASH_BOUNDARY``；任一失败只收 ``ABORTED``。"""
        self._stage = TaskStage.UPLOAD
        adapter = self._adapter
        live = self._live_device or self._device
        # 逐组件解析：组件同升时这里有两份包（CPLD + 固件），顺序 CPLD → 固件。
        targets = self._resolve_component_manifests(task)
        if adapter is None or not targets:
            return self._transition(
                task,
                to_state=TaskFsmState.ABORTED,
                message="未绑定 Adapter 或未解析出任何组件的 Manifest，无法上传（fail-closed）",
                error_code=ErrorCode.UPLOAD_VERIFY_FAILED,
            )
        # 把本机已上传过的同固件路径接到 Adapter 上：它据此远端复制而不是重传
        # （实测哈希后才复用，见 ``DeviceAdapter._try_reuse_remote_firmware``）。
        adapter.reuse_candidates = (  # type: ignore[method-assign]
            lambda _fw, _self=self: _self._reuse_candidates(_fw)
        )
        # **逐组件上传**（组件化升级，2026-10-15）：两份包都要送到目标机再去刷。
        # 全部上传完才跳 UPLOAD_VERIFY —— §14 表里 UPLOADING 没有直达 FLASH_BOUNDARY 的边。
        for component, component_manifest in targets:
            uploaded = adapter.upload(live, component_manifest)
            if not uploaded.is_success:
                return self._transition(
                    task,
                    to_state=TaskFsmState.ABORTED,
                    message=(f"上传失败（{_component_label(component)}）：{uploaded.message}"),
                    error_code=uploaded.error_code or ErrorCode.UPLOAD_VERIFY_FAILED,
                )
            # 记下"本主机已经把这份固件送到了哪个远端目录"，供同主机后续设备复用
            # （见 :meth:`_reuse_candidates` 与 ``DeviceAdapter._try_reuse_remote_firmware``）。
            self._remember_uploaded_firmware(adapter, component_manifest)
        # 上传成功≠可以刷：§14 表里 ``UPLOADING`` 的出边只有 ``ABORTED`` / ``BLOCKED`` /
        # ``UPLOAD_VERIFY``，**没有** ``FLASH_BOUNDARY`` —— 少了这一跳，真机上一切到
        # "上传后复校"就抛 ``IllegalStateTransition`` 穿透线程池（整批中断、不出报告）。
        # ``UPLOAD_VERIFY`` 才是下面那次 flash 前复校的合法归属状态。
        task = self._transition(
            task,
            to_state=TaskFsmState.UPLOAD_VERIFY,
            message=f"上传完成（{uploaded.message}），flash 前复校远端哈希",
        )
        # 上传后复校远端哈希（防目标机侧被改写，§18 第 3 条）—— **每个组件各校一次**。
        for component, component_manifest in targets:
            remote = adapter._remote_firmware_path(component_manifest)
            if not remote:
                continue
            verified = adapter._verify_remote_sha256(remote, component_manifest.firmware.sha256)
            if verified is not None:
                return self._transition(
                    task,
                    to_state=TaskFsmState.ABORTED,
                    message=(
                        f"远端哈希校验失败（{_component_label(component)}）：{verified.message}"
                    ),
                    error_code=verified.error_code or ErrorCode.FW_SHA256_MISMATCH,
                )
        self._emit(
            task,
            TaskEventName.UPLOAD_VERIFIED,
            message="固件已上传并远端复校 SHA256（"
            + "、".join(_component_label(component) for component, _ in targets)
            + "）",
        )
        return self._transition(
            task,
            to_state=TaskFsmState.FLASH_BOUNDARY,
            message="上传校验完成，即将越过 FLASH_BOUNDARY",
        )

    # ---- 同主机固件复用 ------------------------------------------------ #
    def _remember_uploaded_firmware(self, adapter, manifest: FirmwareManifest) -> None:
        """记下本主机已上传的固件路径（供同主机后续设备复用，省一次 SFTP）。"""
        cache = self._upload_cache
        if cache is None:
            return
        key = self._firmware_fingerprint(manifest)
        if key is None:
            return
        remote = getattr(adapter, "_remote_firmware_path", None)
        if remote is None:
            return
        try:
            path = remote(manifest)
        except Exception:
            return
        if path:
            cache.add((self._host.id, str(path), *key))

    def _reuse_candidates(self, manifest: FirmwareManifest) -> tuple[str, ...]:
        """把缓存里**本主机**已有的同指纹固件路径交给 Adapter 去实测复用。

        ``Adapter`` 侧只拿候选去 ``sha256sum`` 实测，不信任这份缓存本身 —— 目标机
        上的 ``/tmp`` 文件随时可能被清理或改写（见
        ``DeviceAdapter._try_reuse_remote_firmware``）。
        """
        cache = self._upload_cache
        if cache is None:
            return ()
        key = self._firmware_fingerprint(manifest)
        if key is None:
            return ()
        current = ""
        remote = getattr(self._adapter, "_remote_firmware_path", None)
        if remote is not None:
            try:
                current = str(remote(manifest) or "")
            except Exception:
                current = ""
        # 读快照而不是直接迭代：缓存按主机共享，``max_devices_per_host > 1`` 时同主机
        # 多张卡并发执行，直接迭代会与并发的 ``add`` 竞态（见 UploadCache 的说明）。
        snapshot = cache.snapshot()
        candidates = [
            str(path)
            for host_id, path, sha, rollback in snapshot
            if host_id == self._host.id and (sha, rollback) == key and str(path) != current
        ]
        # ``dict.fromkeys`` 既去重又保序；再截断到上限（见 _MAX_REUSE_CANDIDATES）。
        return tuple(dict.fromkeys(candidates))[:_MAX_REUSE_CANDIDATES]

    @staticmethod
    def _firmware_fingerprint(manifest: FirmwareManifest | None) -> tuple[str, str] | None:
        """``(固件sha256, 回滚sha256)``；缺哈希返回 ``None``（**不**参与去重）。

        哈希缺失意味着无法证明两份文件相同 —— 宁可多传一次，也不能拿一份来路
        不明的镜像去刷第二张卡。
        """
        firmware = getattr(manifest, "firmware", None)
        sha = getattr(firmware, "sha256", None) if firmware is not None else None
        if not sha:
            return None
        rollback = getattr(getattr(manifest, "rollback", None), "sha256", None) or ""
        return (str(sha), str(rollback))

    # ==================================================================
    # 后段（越过 FLASH_BOUNDARY：允许进入回滚链路）
    # ==================================================================
    def _upgrade(self, task: UpgradeTask) -> UpgradeTask:
        """提交-轮询执行 flash。

        **状态与阶段同刻切换**（现场反馈"状态：刷写中，日志/命令与输出却仍是刷写前校验"）：
        ``flash_boundary_crossed`` 早在 :meth:`_upload_and_verify` 进入
        :data:`TaskFsmState.FLASH_BOUNDARY` 时已置位（见 ``StateManager.transition``），
        本方法**不再**在入口就把 FSM 推到 ``UPGRADING``（展示为「刷写中」）。那段只读守卫
        期间状态停在 ``FLASH_BOUNDARY``（「即将刷写」），与 :data:`TaskStage.PRE_FLASH`
        （「刷写前校验」）口径一致；只有真正要下发 flash 时才 ``FLASH_BOUNDARY → UPGRADING``
        并把 ``_stage`` 翻到 :data:`TaskStage.UPGRADE`，让「刷写中」与「刷写固件」同一刻出现。
        延后 ``UPGRADING`` 不影响越界标志与回滚资格 —— 二者都由更早的 ``FLASH_BOUNDARY``
        入口决定（§14 约束 5）。

        **阶段归属分两段**（现场反馈 JOB-20260924T090739）：本方法开头那几步是
        **只读**的（下发前 cIndex 复校要跑一条 ``ps3cli /call show all``），
        它们归 :data:`TaskStage.PRE_FLASH`；真正下发 flash 之后才是
        :data:`TaskStage.UPGRADE`。整段都算 ``UPGRADE`` 时，日志里会出现
        「刷写固件 · ps3cli /call show all 成功」—— 现场据此以为刷写命令被写错了，
        而那一刻真正的 flash 命令还没下发（详见 ``TaskStage.PRE_FLASH`` 的注释）。

        ``PRE_FLASH`` 这一段里有**三条**只读命令（2026-09-27 现场复核）：
        ``resolve_controller_index``（cIndex 复校）与 ``controller_binding_of``
        （型号复核）各一条 ``/call show all``，第三条是绑定留痕
        :meth:`_controller_binding_note` —— 它与第二条问的是同一件事，走
        :meth:`_binding_evidence` 的缓存后不再重发；且它的调用点在翻阶段之前，
        所以"缓存未命中"时也不会顶着「刷写固件」的名头进日志。
        """
        self._stage = TaskStage.PRE_FLASH
        adapter = self._adapter
        manifest = self._manifest
        live = self._live_device or self._device
        # 只读守卫期间：状态仍停在 FLASH_BOUNDARY（「即将刷写」），与下面的 PRE_FLASH
        # 「刷写前校验」一致；此处**不**推 UPGRADING，否则会出现"状态刷写中、日志仍刷写前校验"。
        if adapter is None or manifest is None:
            # ``FLASH_BOUNDARY`` 之后唯一合法的失败入口是先越到 ``UPGRADING``，再走统一的
            # post-flash 失败出口（``UPGRADE_FAILED`` 只能由 ``UPGRADING``/``VERIFYING`` 到达）。
            return self._fail_post_flash(
                self._transition(task, to_state=TaskFsmState.UPGRADING, message="下发 flash 命令"),
                ErrorCode.UPGRADE_COMMAND_FAILED,
                "未绑定 Adapter/Manifest",
            )

        # **进入刷写前校验窗口：先丢掉 Adapter 里那份"控制器明细"旧快照**（V1.23）。
        #
        # 本窗口内的两条只读校验 —— ``resolve_controller_index``（cIndex 复校）与
        # ``controller_binding_of``（型号复核）—— 问的是同一条 ``/call show all``；
        # 不缓存就会把同一条命令连发两遍（现场：03:15:54.534 与 03:15:55.944 逐字相同）。
        # 缓存让它们共用**一条**，但必须在这里清一次：``_controller_detail_text``
        # 在发现期（``discover``）与备份期（``_index_for``）也会被读，
        # 若沿用那份文本，下面的 cIndex 复校就变成"拿旧文本跟自己比"、
        # ``CONTROLLER_INDEX_DRIFT`` 永远报不出来 —— 而它拦的是"命令打到别的卡上"。
        adapter.reset_controller_snapshot()

        # 命令下发前重新解析 cIndex，与 Preflight 期解析结果比对（§17.1 cIndex 一致性）
        drift = self._check_controller_index_drift(task, live)
        if drift is not None:
            return self._fail_post_flash(
                self._transition(task, to_state=TaskFsmState.UPGRADING, message="下发 flash 命令"),
                ErrorCode.CONTROLLER_INDEX_DRIFT,
                drift,
            )

        # 到这里才真的要去写设备：此后下发的每一条命令都属"刷写固件"。
        #
        # ⚠️ 绑定证据必须在**翻阶段之前**取。它读的是 ``storcli64 /call show all``
        # （只读），落在 ``UPGRADE`` 之后就会被记成「刷写固件 · storcli64 /call show all」
        # —— 现场据此以为刷写命令被写错了（V1.13 现场反馈，与 ``PRE_FLASH`` 同一类问题）。
        # 正常情况下这一步命中 :meth:`_binding_evidence` 的缓存、一条命令都不发；
        # 但"缓存未命中"是合法路径，标签不能靠缓存兜着。
        binding_note = self._controller_binding_note(live)
        # 真正下发 flash：此刻 FSM 与阶段标签同步翻到"刷写中"/"刷写固件"。
        task = self._transition(task, to_state=TaskFsmState.UPGRADING, message="下发 flash 命令")
        self._emit(task, TaskEventName.UPGRADE_STARTED, message="升级开始")
        self._stage = TaskStage.UPGRADE
        # flash 目标：**逐组件、顺序 CPLD → 固件**（组件化升级，2026-10-15）。
        # 顺序的依据见 ``build_pair_entry``：ps3cli 的固件命令自带 ResetNow，先刷它
        # 会在 CPLD 之前先复位一次。这里的 ``targets`` 已按 ``COMPONENT_ORDER`` 排好。
        targets = self._resolve_component_manifests(task)
        if not targets:
            return self._fail_post_flash(
                task,
                ErrorCode.UPGRADE_COMMAND_FAILED,
                "未解析出任何组件的 Manifest",
            )
        for component, component_manifest in targets:
            # 绑定证据必须与 flash 命令同一次事件留痕：事后要回答"刷的是哪张卡"，
            # 只有命令文本是不够的（命令里只有 c1，看不出 c1 当时指的是哪张卡）。
            self._emit(
                task,
                TaskEventName.UPGRADE_COMMAND_SENT,
                message=f"{_component_label(component)} flash 命令已下发（越过 FLASH_BOUNDARY）"
                + (f"｜{binding_note}" if binding_note else "")
                + (f"；{self._flash_notice}" if self._flash_notice else ""),
            )
            task = self._mark_component(task, component, flash_issued=True)
            result = adapter.upgrade(live, component_manifest)
            self._emit(
                task,
                TaskEventName.UPGRADE_FINISHED,
                message=result.message,
                error_code=result.error_code,
            )
            if not result.is_success:
                task = self._mark_component(
                    task,
                    component,
                    outcome=ComponentOutcome.FAILED,
                    error_code=result.error_code or ErrorCode.UPGRADE_COMMAND_FAILED,
                )
                # 后面的组件**一个都没碰**：显式记 NOT_ATTEMPTED，而不是留 ``None``。
                # 两者不是一回事：``None`` 是"不知道"，NOT_ATTEMPTED 是"确实没开始"——
                # 报告与现场处置都要能一眼看出设备被写到了哪一步。
                failed_at = next(
                    index for index, pair in enumerate(targets) if pair[0] is component
                )
                for later, _ in targets[failed_at + 1 :]:
                    task = self._mark_component(task, later, outcome=ComponentOutcome.NOT_ATTEMPTED)
                return self._fail_post_flash(
                    task,
                    result.error_code or ErrorCode.UPGRADE_COMMAND_FAILED,
                    f"{_component_label(component)} flash 失败：{result.message}"
                    + _pair_progress_suffix(task, component),
                )
            task = self._mark_component(task, component, outcome=ComponentOutcome.SUCCEEDED)
        # **组件之间不等待**（D3：CPLD 刷完卡不复位，中间停一段既无依据也白拖时间）。
        # 稳定期只在整个 Task 的最后一次 flash 之后给一次。
        # flash 已成功返回：统一给设备一段复位/驱动重载的稳定期，再进存在性探测与
        # 版本校验。带 ``resetnow`` 的刷写会立刻打断厂商 CLI 的 ioctl，等不到就绪
        # 就回读会把一次成功的升级误判成 ``VERIFY_VERSION_MISMATCH``（见常量说明）。
        # 受 Task 总超时约束：不越过 ``self._deadline``（无截止时按满额等）。
        settle = float(POST_FLASH_SETTLE_SECONDS)
        if self._deadline is not None:
            settle = min(settle, max(0.0, self._deadline - time.monotonic()))
        if settle > 0:
            self._emit(
                task,
                TaskEventName.POST_FLASH_SETTLE,
                message=f"flash 已成功，等待设备稳定 {settle:.0f}s 后再校验（避开复位后的驱动未就绪暂态）",
            )
            time.sleep(settle)
        return self._transition(
            task,
            to_state=TaskFsmState.REBOOT_DECISION,
            message="flash 命令成功返回",
        )

    def _reboot_decision(self, task: UpgradeTask) -> UpgradeTask:
        """依据 **Task 携带的重启意图**（``task.reboot_required``）分流。

        * 需重启 → 挂起在 ``REBOOT_PENDING``：本机其他设备可能还在刷，**不能在这里
          就地重启**（重启会把同机正在刷写/上传的设备一并打断）。真正的重启由编排层
          在该主机全部设备收口后统一执行（见 :meth:`run_host_reboot`）；
        * 无需重启 → 直接进入存在性探测（保持原语义）。

        **``task.reboot_required`` 是这条链路上唯一的口径来源**，而它的值只能来自
        **操作员在第 2 步的必选**「机器是否重启」：``build_tasks_from_plan`` 按计划条目上的
        ``reboot_after_upgrade`` 一次性盖章到 Task，执行期**没有任何地方**再写它
        （§17.3 的"选择优先"靠这条保证）。

        曾经这里读的是 Manifest —— 于是选「不重启」的机器照样被判「需重启」并挂起，
        而本任务又在 ``run()`` 的 ``finally`` 里关掉了连接，挂起重启时必然失败，
        最终把一次**已经刷写成功**的升级报成 ``HOST_UNREACHABLE``。
        后来又演变成另一种错法：``_plan_guard`` / ``_upgrade`` 的 ``payload`` 里带了
        ``reboot_required``，被 :meth:`_transition` 合并写回 Task，把计划上的 ``False``
        在开跑几秒后覆盖成 Manifest 的 ``True`` —— 现场 JOB-20260924T113726
        （计划两条 ``reboot_after_upgrade: false``）照样下发了 ``shutdown -r now``。
        两个来源都已移除，只留计划条目这一个。
        """
        if not task.reboot_required:
            return self._transition(
                task,
                to_state=TaskFsmState.DEVICE_PRESENCE_PROBE,
                message="操作员选择不重启，直接进入设备存在性探测",
                event=TaskEventName.REBOOT_CONFIRMED,
            )
        return self._transition(
            task,
            to_state=TaskFsmState.REBOOT_PENDING,
            message="操作员选择重启：等本机全部设备升级完成后统一重启（不逐台重启）",
        )

    def _reboot_subflow(self, task: UpgradeTask) -> UpgradeTask:
        """采集重启风险因子并留痕 → 重启主机 → 双通道等待 → 重连。

        **两条调用路径**：

        * **主机级统一重启**（操作员选了「机器是否重启=是」）：由
          :meth:`run_host_reboot` 在该主机**全部设备收口后**调用，进入态是
          ``REBOOT_PENDING``；
        * **逐台就地重启**（CLI 未给选择、退回按 Manifest）：进入态是
          ``REBOOT_RISK_CONFIRM`` —— 与旧行为一致。

        **不再逐台征询确认**：高风险确认已前移到执行前的一次性整体弹窗（批量升级的
        意义就在于此）；这里仍采集因子并把 ``risk_level`` 升为 ``high``，供报告高亮
        与事后审计，但采集结果**不再阻断**重启流程。
        """
        return self._enter_host_reboot(task, source_state=task.state)

    def run_host_reboot(self, task: UpgradeTask) -> UpgradeTask:
        """**主机级统一重启**：本机全部设备升完后重启一次，再回到验证链路。

        由编排层在主机屏障处调用（见 :meth:`~firmware_manager.core.orchestrator.
        JobOrchestrator._reboot_hosts_after_upgrade`）。传入的 ``task`` 必然停在
        ``REBOOT_PENDING``（flash 已成功、等待本机其他设备）。**幂等**：任何非
        ``REBOOT_PENDING`` 的传入态都原样返回 —— 编排层可能对同一台主机的多条
        Task 各调一次，只有第一条会真正推进。

        与旧的逐台重启相比，变化只有"何时重启"：由"这台刷完立刻重启"变成
        "这台所在主机全部刷完、最后才重启"。

        **必须先建连**：``run()`` 的 ``finally`` 已 ``_close_transport()``，而重启
        发生在它**之外**（主机屏障）。不建连就调 :meth:`_enter_host_reboot`，
        ``_issue_reboot`` 会因为 ``self._executor is None`` 直接返回 False，
        于是把一次**根本没下发过 reboot** 的情况报成「重启指令下发失败（主机已失联）」
        → ``HOST_UNREACHABLE``。连接建不起来时**不能**记成"主机不可达"（那是在
        断言机器挂了）：这里收成一个诚实的失败终态，把真实原因（连不上，所以没重启）
        写进 message。
        """
        if task.state is not TaskFsmState.REBOOT_PENDING:
            return task
        return self._enter_host_reboot(task, source_state=TaskFsmState.REBOOT_PENDING)

    def ensure_connected_for_host_reboot(self, task: UpgradeTask) -> UpgradeTask | None:
        """重启/续跑前把 SSH 通道建回来；失败返回**已收口的 Task**（调用方直接返回它）。

        成功返回 ``None``（调用方继续走 :meth:`run_host_reboot` /
        :meth:`continue_after_reboot`）。

        **为什么必须有这一步**：``run()`` 的 ``finally`` 关掉了连接，而重启发生在
        它之外（主机屏障）。不建连就调 :meth:`_enter_host_reboot`，
        ``_issue_reboot`` 会因 ``self._executor is None`` 直接返回 False，把一次
        **根本没下发过 reboot** 的情况报成「重启指令下发失败（主机已失联）」。
        于是现场看到"版本已经和目标版本一致，状态却是主机不可达"，而机器其实
        从头到尾没重启过 —— 归因完全反了。

        失败落 ``HOST_UNREACHABLE``（用户口径：连不上就是不可达、本次升级算没验完），
        但 ``error_code`` 用**真实原因**（``SSH_CONNECT_FAILED`` 而非
        ``HOST_UNREACHABLE``）—— 错误码是排障入口，不能替换成"更贴切"的那一个。
        """
        result = self._ensure_ssh()
        if result.is_success:
            return None
        code = result.error_code or ErrorCode.SSH_CONNECT_FAILED
        failed = self._transition(
            task,
            to_state=TaskFsmState.HOST_UNREACHABLE,
            message=(
                f"升级收尾通道建立失败（{result.message}）：未下发重启、也未做升级后校验。"
                "固件已写入设备（flash 已成功返回）但**未激活**。网络恢复后请重新下发"
                "冷启动/重启，再用 fwmanager scan 重读设备版本，核对是否达到目标版本。"
                "（本机全程未被重启，并非主机失联。）"
            ),
            error_code=code,
        )
        return self.settle_final(failed)

    def continue_after_reboot(self, task: UpgradeTask) -> UpgradeTask:
        """重启决策之后继续推进：设备存在性探测 → 验证 →（失败则）回滚链路。

        与 :meth:`_advance` 的**尾段同源**，但绝不重跑 ``upload`` / ``upgrade`` ——
        重启已经发生，再走一遍 flash 等于把设备刷第二次。进入态应为
        ``DEVICE_PRESENCE_PROBE``（无论是真重启后重连，还是"跳过重启"直接探测）。

        ⚠️ 本方法是**新建 Runner** 的入口（主机屏障处 ``_make_runner``），所以
        :meth:`_verify` 内部必须用 :meth:`_ensure_manifest` 取 Manifest ——
        这里没有 ``_match`` 帮它绑定。
        """
        if task.state is TaskFsmState.DEVICE_PRESENCE_PROBE:
            task = self._presence_probe(task)
            if task.state in TERMINAL_TASK_STATES:
                return task
        task = self._verify(task)
        if task.state in TERMINAL_TASK_STATES:
            return task
        return self._settle_upgrade_failure(task)

    def _enter_host_reboot(self, task: UpgradeTask, *, source_state: TaskFsmState) -> UpgradeTask:
        """重启主机 → 等回环 → 重连 → 设备存在性探测（两条重启路径的公共实现）。

        ``source_state`` 只用于把**旧路径**（``REBOOT_RISK_CONFIRM``）先补推一步
        （采集风险因子后进 ``REBOOTING``），新路径（``REBOOT_PENDING``）直接进
        ``REBOOTING``。
        """
        self._stage = TaskStage.REBOOT
        live = self._live_device or self._device
        engine = self._build_preflight_engine((self._manifest,) if self._manifest else ())
        factors = engine.reboot_risk_confirm(host=self._host, device=live, task=task)
        risky = bool(factors)

        task = self._emit(
            task,
            TaskEventName.REBOOT_CONFIRMED,
            message=(
                "重启风险已在执行前整体确认中放行，风险因子留痕（因子："
                + ("、".join(sorted(item.value for item in factors)) if factors else "无")
                + "）"
            ),
            task_updates={
                "risk_level": RiskLevel.HIGH if risky else task.risk_level,
            },
        )

        manual_ac = self._ac_power_cycle_required()
        reboot_message = "下发重启指令"
        if manual_ac:
            #: 重启证据基线**必须在把「请立即拔电」发给现场之前**取：通知先到、现场手快，
            #: 机器一旦离线这条证据就再也读不到了 —— 而它正是抓短时掉电的唯一依据。
            self._reboot_baseline_boot_id = self._read_boot_id()
            timeout_s = self._settings.timeout.ac_power_off_timeout
            reboot_message = (
                "等待现场 AC 完全掉电：本机固件要求 AC 完全掉电才生效，"
                "平台**不下发任何重启/冷启动命令**；请立即拔掉/切断主机全部 AC 输入，"
                f"彻底断电后再上电（{timeout_s}s 内未观测到离线将按超时收口）"
            )
        task = self._transition(task, to_state=TaskFsmState.REBOOTING, message=reboot_message)
        restarted = self._issue_reboot()
        if not restarted:
            # 原因由 :meth:``_issue_reboot`` 登记（"没装 ipmitool" ≠ "主机失联"）。
            # 终态仍落 ``HOST_UNREACHABLE``：``REBOOTING`` 的失败出边只有它，而且此时
            # 设备**已经被写过**（越过 FLASH_BOUNDARY），按 FSM 的口径不能落 ``BLOCKED``。
            # "原因"由错误码区分 —— 与 ``REBOOT_TIMEOUT`` 沿用同一出路是同一个道理。
            code, message = getattr(self, "_reboot_dispatch_error", None) or (
                ErrorCode.HOST_UNREACHABLE,
                "重启指令下发失败：**没有取得目标机执行通道，本机未重启**"
                "（终态仍记 HOST_UNREACHABLE —— 这是 REBOOTING 的唯一失败出边；"
                "但机器并未失联）。",
            )
            return self._transition(
                task,
                to_state=TaskFsmState.HOST_UNREACHABLE,
                message=message,
                error_code=code,
            )
        dispatch_note = str(getattr(self, "_reboot_dispatch_note", "") or "")
        #: 观测到离线时回调落下的新 Task（只有 AC 分支会写）。
        self._task_after_down_gate = None

        def _on_down_observed() -> None:
            """等拔电 → 等回环：换挡。界面据此把秒表**按新一段重新起算**。

            2026-10-24 现场（JOB-20261024T010313）：两段共用一个 ``WAIT_REBOOT`` 时，
            现场拔完电只看到一个不断增长的"已等待"，无从知道工具是否已看见掉电。
            """
            self._task_after_down_gate = self._transition(
                task,
                to_state=TaskFsmState.WAIT_REBOOT,
                message=(
                    "等待主机回环（已确认现场断电，请上电并等系统起来；判定依据："
                    + self._down_evidence_text()
                    + "）"
                ),
            )

        if manual_ac:
            # AC：``REBOOTING`` 就是"等现场拔电"，**看到断电才**推进到 ``WAIT_REBOOT``。
            # 两段分属两个状态，界面才能把"等拔电"与"等启动"分开计时（并重新起算）。
            recovered = self._wait_until_reachable(
                require_down=True, on_down_observed=_on_down_observed
            )
            if self._task_after_down_gate is not None:
                task = self._task_after_down_gate
        else:
            task = self._transition(
                task,
                to_state=TaskFsmState.WAIT_REBOOT,
                message=("等待主机回环" + (f"（{dispatch_note}）" if dispatch_note else "")),
            )
            recovered = self._wait_until_reachable(require_down=False)
        wait_note = str(getattr(self, "_last_reboot_note", "") or "")
        if not recovered:
            probe = getattr(self, "_last_probe_result", None)
            outbound_hint = ""
            if probe is not None and probe.need_outbound_channel:
                outbound_hint = (
                    "；带外通道显示机器仍带电、只是 OS 未起 —— 请走 BMC/现场介入确认，"
                    "不要重复下发刷写命令"
                )
            elif probe is not None:
                outbound_hint = (
                    f"（末次探测：state={probe.state.value} ssh={probe.ssh_up} "
                    f"带内ping={probe.ping_up} 带外ping={probe.oob_ping_up} 电源={probe.power_on}）"
                )
            if manual_ac:
                # 两条独立预算 → 两种收口：压根没拔电 vs 拔了电没起来。
                went_down = bool(getattr(self, "_last_wait_went_down", False))
                if went_down:
                    timeout_message = (
                        f"AC 完全掉电等待超时：已观测到主机离线，但上电后 "
                        f"{self._settings.timeout.reboot_timeout}s 内未回环，须现场介入{outbound_hint}"
                        + (f"；等待过程：{wait_note}" if wait_note else "")
                    )
                else:
                    #: 两条证据都拿不到才算"现场没拔电"；没取到基线就不能这么说。
                    boot_note = (
                        "；已回读 boot_id：与基线一致，机器确实没有重新启动"
                        if getattr(self, "_reboot_baseline_boot_id", None)
                        else "；未能取到 boot_id 基线，本次仅凭存活采样判定"
                    )
                    timeout_message = (
                        f"AC 完全掉电等待超时：{self._settings.timeout.ac_power_off_timeout}s 内未观测到"
                        f"主机离线（现场可能没有执行 AC 拔电），须现场介入{outbound_hint}"
                        + boot_note
                        + (f"；等待过程：{wait_note}" if wait_note else "")
                    )
            else:
                timeout_message = (
                    f"重启后 {self._settings.timeout.reboot_timeout}s 内主机未恢复"
                    f"（SSH + 带内 Ping + 带外 BMC 多通道判定失联），须现场介入{outbound_hint}"
                    + (f"；等待过程：{wait_note}" if wait_note else "")
                )
            return self._transition(
                task,
                to_state=TaskFsmState.HOST_UNREACHABLE,
                message=timeout_message,
                error_code=ErrorCode.REBOOT_TIMEOUT,
            )
        task = self._transition(
            task,
            to_state=TaskFsmState.RECONNECT,
            message=("主机已回环，重连" + (f"（{wait_note}）" if wait_note else "")),
        )
        reconnected = self._ensure_ssh(reconnect=True)
        if not reconnected.is_success:
            return self._transition(
                task,
                to_state=TaskFsmState.HOST_UNREACHABLE,
                message=f"重启后重连失败：{reconnected.message}",
                error_code=ErrorCode.HOST_UNREACHABLE,
            )
        return self._transition(
            task, to_state=TaskFsmState.DEVICE_PRESENCE_PROBE, message="重连成功"
        )

    def _presence_probe(self, task: UpgradeTask) -> UpgradeTask:
        """设备在否；不可见则进入超时窗内周期 PCI rescan 重探测（§14 关键约束 7）。

        **自身转移要跳过**：转移表把自环判为非法（"重复写同一状态属实现缺陷"，
        见 ``fsm.can_transition``）。两条调用路径的进入态不同 ——
        无需重启时 ``_reboot_decision`` 已把它推到 ``DEVICE_PRESENCE_PROBE``，
        而重启子流程从 ``RECONNECT`` 过来。前者若再转一次自己就抛
        ``IllegalStateTransition``。

        **阶段置为 ``PRESENCE``**：本步下发的是 ``lspci -nnD``（只读），
        过去不置阶段 → 被上一步的 ``UPGRADE`` 盖住，日志里出现
        「刷写固件 · lspci -nnD」（V1.13 现场反馈，与 ``PRE_FLASH`` 同一类问题）。
        """
        self._stage = TaskStage.PRESENCE
        if task.state is not TaskFsmState.DEVICE_PRESENCE_PROBE:
            task = self._transition(
                task, to_state=TaskFsmState.DEVICE_PRESENCE_PROBE, message="探测设备是否在总线上"
            )
        present = self._probe_presence()
        live = self._live_device or self._device
        if self._relocated_from is not None:
            task = self._emit(
                task,
                TaskEventName.PRESENCE_PROBE_RESULT,
                message=(
                    f"设备重新枚举：BDF {self._relocated_from} → {live.pci_address or '—'}"
                    f"（按逻辑索引 {live.controller_index_raw or '—'} 认定为同一张卡，继续校验版本）"
                ),
            )
        if present:
            # 结论必须带**证据**：只说"设备仍在"回答不了"还在的是不是原来那张卡"。
            # ``lspci -nnD`` 只认 BDF 与 PCI ID，读不到固件版本 —— 它在这里的作用
            # 是"卡还在、总线地址没漂"，版本达没达标由下一步的厂商工具回读判定
            # （两条证据缺一不可：卡在但版本没变 = 刷失败；版本变了但卡不在 = 更糟）。
            ids = "/".join(
                part
                for part in (
                    live.pci_vendor_id,
                    live.pci_device_id,
                )
                if part
            )
            self._emit(
                task,
                TaskEventName.PRESENCE_PROBE_RESULT,
                message=(
                    f"设备仍在 PCI 总线（BDF {live.pci_address or '—'}"
                    + (f"，PCI ID {ids}" if ids else "")
                    + "）；固件版本待厂商工具回读确认"
                ),
            )
            return self._transition(task, to_state=TaskFsmState.VERIFYING, message="设备可见")
        self._emit(
            task,
            TaskEventName.PRESENCE_PROBE_RESULT,
            message="首次探测不可见，进入 PCI rescan 重探测窗口",
        )
        task = self._transition(
            task, to_state=TaskFsmState.DEVICE_LOST_PROBE, message="进入设备丢失重探测窗口"
        )
        recovered = self._rescan_until_visible(task)
        if recovered:
            return self._transition(
                task, to_state=TaskFsmState.VERIFYING, message="rescan 后设备恢复可见（暂态不可见）"
            )
        return self._transition(
            task,
            to_state=TaskFsmState.DEVICE_LOST,
            message=(
                f"设备在 {self._settings.timeout.device_lost_probe_window}s 重探测窗口内"
                "始终不可见，确认丢失（CRITICAL，须人工介入）"
                + (
                    "；若为 PCIe Switch，可能刷后重新枚举且逻辑索引/序列号已变，请重新扫描核对 BDF"
                    if self._device.device_type is DeviceType.SWITCH
                    else ""
                )
            ),
            error_code=ErrorCode.DEVICE_LOST,
        )

    @staticmethod
    def _single_component_view(task: UpgradeTask, component: Component) -> UpgradeTask:
        """把多组件 Task 收成"只看这一个组件"的视图，交给既有的单组件校验引擎。

        ``VerifyEngine.verify_upgrade`` 的口径是**单组件**的：它按 ``task.target_version``
        取期望值、按 ``firmware.component`` 取实测字段。而多组件下那条单值视图会**抛**
        （那是给调用方的护栏，不是 bug）。这里精确取出该组件那一项做视图 —— 与
        :meth:`_mark_component` 同一条纪律：调用方已指明组件，所以是精确取，不是猜。
        """
        item = next(
            (entry for entry in task.components if entry.component is component),
            None,
        )
        if item is None:
            return task
        return task.model_copy(update={"components": (item,)})

    def _verify(self, task: UpgradeTask) -> UpgradeTask:
        """三重判据：版本 + 健康 + 配置拓扑与 ``config.txt`` 一致。

        **现场状态必须重新读取**（§2.5 第 2 条）：
        ``self._live_device`` 是 **flash 之前** discovery 的快照，整轮执行期间从不更新，
        而 ``VerifyEngine._actual_version`` 正是从 ``device.firmware_version`` 取"实测版本"。
        不重读就会出现两种失真：刷写工具报成功但固件没生效时，验证拿到的是**旧版本**
        而误判（诊断指向"版本不匹配"，真因却是"根本没重读设备"）；重启激活的场景下
        更会拿老旧快照去判新固件。故这里先定向重发现一次；拿不到时**只**把快照的
        身份/健康交给引擎，版本字段清空（见 :func:`_without_stale_versions`）——
        绝不把"没读到"伪装成"读到了旧版本"，宁可如实报"实测 未知"（fail-closed）。

        **未就绪时有界重试**：刷写后（尤其带 ``resetnow``）厂商 ``show`` 会因驱动重载而
        暂时读不到版本（退出码非 0 / 回显全 ``-``），这属暂态而非升级失败。故这里走
        :meth:`_refresh_until_ready`：读到版本就返回，读不到则按固定间隔重发 ``show``
        重读，轮数用尽仍读不到才交由验证引擎 fail-closed 判失败。
        """
        self._stage = TaskStage.VERIFY
        from ..verify.verifier import actual_version_of

        refreshed = self._refresh_until_ready(task)
        live = refreshed or self._live_device or self._device
        if refreshed is None:
            # 重发现没拿到设备：``live`` 是刷写前（或更早）的快照，它的版本**不是本次
            # 实测值**。绝不能把旧版本原样交给验证引擎 —— 那会把"没读到"报成"读到了
            # 旧版本"，排障方向完全相反（现场 2026-10-22：设备已到 2.10.0.7，却报
            # "实测 2.8.0.2 ≠ 目标 2.10.0.7"）。快照的身份/健康仍可用，只有版本按
            # "未知"fail-closed，并明确留痕说明升级后没读到设备（不猜、不冒充）。
            task = self._emit(
                task,
                TaskEventName.STATE_TRANSITION,
                message=(
                    "升级后未能重新发现本设备：读不到实测版本，按「未知」判定（fail-closed）；"
                    "请重新扫描后人工核对实际固件版本"
                ),
            )
            live = _without_stale_versions(live)
        # 用 ``_ensure_manifest()`` 而不是裸读 ``self._manifest``：重启续跑走的是
        # 编排层**新建**的 Runner，它的 ``_manifest`` 从未被 ``_match`` 赋值
        # （详见 :meth:`_ensure_manifest`）。裸读会让"重启后的版本校验"在
        # 任何需要重启的 Job 上必然判 ``未绑定 Manifest``。
        manifest = self._ensure_manifest()
        # 自环要跳过：``_presence_probe`` 已把状态推到 ``VERIFYING`` 时才调到这里，
        # 再转一次自己属非法转移（``can_transition`` 显式拒绝自环）。
        if task.state is not TaskFsmState.VERIFYING:
            task = self._transition(task, to_state=TaskFsmState.VERIFYING, message="开始验证")
        if manifest is None:
            return self._fail_post_flash(
                task,
                ErrorCode.VERIFY_VERSION_MISMATCH,
                "未绑定 Manifest（固件仓库不可读 / 未命中 / 命中多个），无法执行升级后校验（fail-closed）",
            )
        # **逐组件校验**（组件化升级，2026-10-16）：只验主体那一份，会让"CPLD 没生效、
        # 固件达标"被判成 SUCCESS —— 那正是最危险的静默假成功。
        targets = self._resolve_component_manifests(task)
        if not targets:
            return self._fail_post_flash(
                task,
                ErrorCode.VERIFY_VERSION_MISMATCH,
                "未解析出任何组件的 Manifest，无法执行升级后校验（fail-closed）",
            )
        backup = self._load_backup()
        engine = self._build_verify_engine()
        failures: list[str] = []
        failure_code: ErrorCode | None = None
        for component, component_manifest in targets:
            label = _component_label(component)
            verdict = engine.verify_upgrade(
                host=self._host,
                task=self._single_component_view(task, component),
                device=live,
                firmware=component_manifest,
                backup=backup,
            )
            self._emit(
                task,
                TaskEventName.VERIFY_FINISHED,
                message=f"[{label}] {verdict.message}",
                error_code=verdict.error_code,
            )
            # 验证阶段重新 Discovery 读到的**实测版本**回写进**该组件**的 current_version：
            # 使「任务执行」页「目标版本」列与报告都能显示"更新后设备到底在哪个版本"
            # （成功=达标版本，失败=未达标的真实版本）。original_version 仍保留更新前基准。
            task = self._mark_component(
                task,
                component,
                current_version=actual_version_of(live, component=component),
                outcome=(
                    ComponentOutcome.SUCCEEDED if verdict.is_success else ComponentOutcome.FAILED
                ),
                error_code=verdict.error_code,
            )
            if not verdict.is_success:
                failures.append(f"{label}：{verdict.message}")
                if failure_code is None:
                    failure_code = verdict.error_code or ErrorCode.VERIFY_VERSION_MISMATCH
        if failures:
            return self._transition(
                task,
                to_state=TaskFsmState.UPGRADE_FAILED,
                message="升级验证失败：" + "；".join(failures),
                error_code=failure_code or ErrorCode.VERIFY_VERSION_MISMATCH,
            )
        # **全部组件都达标**之后才验同卡兄弟（§11.3）：任一组件没达标都已在上面收口。
        # 整卡生效是厂商行为，不是我们能保证的事实 —— 所以每个组件各验一遍。
        for component, component_manifest in targets:
            sibling_failure = self._verify_card_siblings(task, component_manifest, component)
            if sibling_failure is not None:
                # 主控制器达标、同卡兄弟没跟上 —— 结果同样是"没刷成目标状态"，
                # 故与验证失败走同一出口（UPGRADE_FAILED → FAILED），保留真实归因。
                return self._transition(
                    task,
                    to_state=TaskFsmState.UPGRADE_FAILED,
                    message=f"升级验证失败：{sibling_failure.message}",
                    error_code=sibling_failure.error_code or ErrorCode.VERIFY_VERSION_MISMATCH,
                )
        return self._transition(
            task,
            to_state=TaskFsmState.SUCCESS,
            message="升级验证通过（版本 + 健康 + 配置拓扑三重判据；"
            + "、".join(f"{_component_label(component)}实测达目标" for component, _ in targets)
            + "）",
        )

    def _verify_card_siblings(
        self,
        task: UpgradeTask,
        manifest: FirmwareManifest,
        component: Component = Component.FIRMWARE,
    ):
        """同卡其余控制器的版本校验（§11.3，2026-09-30）—— ``None`` 表示全部达标。

        **为什么必须逐个验**：厂商刷写是**整卡生效**的（Linkdata 2230-18i 刷 ``/c1``
        之后 ``/c0`` 的固件也跟着变），但"整卡生效"是厂商行为，不是我们能保证的事实。
        只验主控制器就会出现"报告说成功、另一个控制器还停在旧版本"的**静默漏刷** ——
        那种失败要到下次盘点才被发现，而期间这张卡一直跑着两个不同版本的固件。

        任一成员读不到或版本不符一律判失败（fail-closed），并在消息里明确写出
        "须人工核对整卡版本"，而不是含糊地报一句"验证失败"。

        **按组件取版本**（2026-10-16）：固件与 CPLD 是两个独立的版本号，读错字段会拿
        固件版本去比 CPLD 目标 —— 每一次 CPLD 升级都会在刷完之后被判失败。
        """
        from ...core.models.adapter_result import AdapterResult
        from ..verify.verifier import actual_version_of

        members = [member for member in task.card_members if member.device_id != task.device_id]
        if not members:
            return None  # 单控制器卡 / 老计划：与合并前的行为完全一致
        target = manifest.target_version
        for member in members:
            label = member.controller_alias or member.pci_address or member.device_id
            live = self._discover_card_member(member)
            if live is None:
                return AdapterResult.failed(
                    ErrorCode.VERIFY_VERSION_MISMATCH,
                    f"同卡控制器 {label}（{member.device_id}）升级后不可见，"
                    "无法确认整卡版本（fail-closed）",
                )
            actual = actual_version_of(live, component=component) or ""
            if not actual:
                return AdapterResult.failed(
                    ErrorCode.VERIFY_VERSION_MISMATCH,
                    f"同卡控制器 {label} 升级后读不到版本号，无法确认整卡版本（fail-closed）",
                )
            order = version_compare(actual, target)
            if order.error_code is not None:
                return AdapterResult.failed(
                    ErrorCode.VERIFY_VERSION_MISMATCH,
                    f"同卡控制器 {label} 版本无法比较（fail-closed）："
                    f"实测={actual!r} 目标={target!r}（{order.error_code.value}）",
                )
            if order.order != 0:
                return AdapterResult.failed(
                    ErrorCode.VERIFY_VERSION_MISMATCH,
                    f"同卡控制器 {label} 未达目标版本：实测={actual} 目标={target}；"
                    "本卡可能是各控制器独立 flash 的型号，须人工核对整卡固件版本",
                )
        return None

    def _discover_card_member(self, member) -> Device | None:
        """按成员快照重新发现该控制器，返回最新快照；失败返回 ``None``。

        **按 BDF 匹配，不做 ``device_id`` 精确匹配**：``device_id`` 是按
        ``BDF → serial → board_id`` **派生**的，而 discovery 在不同时刻读到的
        serial 可能不同 —— "上次没读到、这次读到了"会让派生出的名字多出 serial 后缀
        （``upsert_devices`` 对同一插槽沿用旧名字，于是**库里**的名字与**实测**派生的
        名字本来就可能不同，见 ``PlanConsistencyCheck.check_identity`` 的说明）。
        拿计划期的 ``device_id`` 去精确匹配执行期的发现结果，会因为这种**正常差异**
        误报"成员不可见"，把一次成功的升级判死。BDF 来自 PCI 拓扑，两侧必然一致，
        故以它为主判据；``device_id`` 仅作兜底（老计划可能没有 BDF）。

        与 :meth:`_refresh_live_device` 同一套机制（同样的 Adapter 范围收窄、
        同样的 ``on_command`` 观察点，保证成员那几条读版本命令也进设备日志），
        区别只是目标由参数给出 —— 同卡成员在本次执行里没有自己的 Runner，
        拿不到 ``self._live_device``。
        """
        from ..discovery.engine import DiscoveryEngine

        device_types, adapter_names = self._discovery_scope()
        try:
            found = DiscoveryEngine(
                host=self._host,
                settings=self._settings,
                device_types=device_types,
                adapter_names=adapter_names,
                on_command=self._note_remote,
            ).discover()
        except Exception:
            return None
        if not found.is_success:
            return None
        return _match_card_member(member, list(found.payload.get("devices", [])))

    # ==================================================================
    # 回滚链路
    # ==================================================================
    #     def rollback_enabled(self) -> bool:
    #         """自动回滚是否开启（``execution.max_rollback_attempts > 0``）。

    #         **默认关闭**（``DEFAULT_MAX_ROLLBACK_ATTEMPTS == 0``，V1.3 起的用户口径）：
    #         刷写失败后把设备再刷一遍（哪怕刷回旧版本）本身就是一次写操作，风险高于
    #         "停下来等人"。关闭时**不得**再做任何回滚相关的检查、判断与日志
    #         （用户口径 2026-09-24）。

    #         判据与 :meth:`~firmware_manager.core.rollback.manager.RollbackManager.decide`
    #         的预算闸门同源（同一个 ``settings.execution.max_rollback_attempts``），
    #         这里只是把它**提前**到链路入口 —— 否则关闭回滚也要先走一遍
    #         ``ROLLBACK_DECISION`` 才能收口。

    #         读不到配置时**按关闭处理**（fail-safe：宁可少刷一次设备）。
    #         """
    #         try:
    #             return int(self._settings.execution.max_rollback_attempts) > 0
    #         except Exception:
    #             return False

    def _settle_upgrade_failure(self, task: UpgradeTask) -> UpgradeTask:
        """flash 后失败的**唯一出口**：直接落 ``FAILED``，保留真实归因。

        **回滚功能已按用户口径停用（2026-09-29）**：升级失败后不再进入任何回滚
        链路，一律落 ``FAILED`` 并转人工处置。原先"自动回滚开启则走回滚链路"的
        分支保留为下方注释，便于将来恢复。

        这里保留 ``task.error_code`` / ``task.error_message``（升级失败的真实归因）
        —— 错误码是排障入口，不能被收口层"更贴切"的码替换掉。
        """
        # 回滚功能已停用：不再进入回滚链路（原分支保留备查）。
        # if self.rollback_enabled():
        #     return self._rollback_chain(task)
        reason = (task.error_message or "").strip() or "升级失败（工具未附带原因说明）"
        return self._transition(
            task,
            to_state=TaskFsmState.FAILED,
            message=f"{reason}｜设备需人工核对实际固件版本",
            error_code=task.error_code or ErrorCode.VERIFY_VERSION_MISMATCH,
            task_updates={"rollback_result": RollbackResult.NOT_ATTEMPTED},
        )

    #     def _rollback_chain(self, task: UpgradeTask) -> UpgradeTask:
    #         """决策 → 预检 → **重新上传** → 执行 → 双条件验证（§15.1）。"""
    #         from ..rollback.manager import RollbackManager

    #         self._stage = TaskStage.ROLLBACK
    #         live = self._live_device or self._device
    #         manifest = self._ensure_manifest()
    #         task = self._transition(
    #             task,
    #             to_state=TaskFsmState.ROLLBACK_DECISION,
    #             message="进入回滚决策",
    #             event=TaskEventName.ROLLBACK_STARTED,
    #         )
    #         if manifest is None:
    # 保留**升级失败的真实归因**：错误码是排障入口，被回滚侧的原因替换掉
    # 会让现场看到"失败原因是无法回滚"而查不到真因（旧实现在这里写死
    # ``ROLLBACK_NO_ARTIFACT``，2026-09-24 现场就是这么被误导的）。
    #             return self._transition(
    #                 task,
    #                 to_state=TaskFsmState.FAILED,
    #                 message=(
    #                     f"{(task.error_message or '升级失败').strip()}"
    #                     "｜回滚未尝试：未绑定 Manifest（仓库不可读 / 未命中 / 命中多个）"
    #                 ),
    #                 error_code=task.error_code or ErrorCode.ROLLBACK_NO_ARTIFACT,
    #                 task_updates={"rollback_result": RollbackResult.NOT_ATTEMPTED},
    #             )

    # **必须把 Adapter 一起注入**：RollbackManager 的 decide / precheck / execute /
    # verify 全部经 ``_require_adapter()`` 取回滚命令与**实测**版本（§10.3 要求现测，
    # 不读快照）。此前这里没传 adapter，于是 ``_require_adapter()`` 抛 ``FwManagerError``
    # —— 而 ``run()`` 只有 ``try/finally``（释放锁）、没有 except，异常会穿透到
    # ``ThreadPoolExecutor.map``，**整批主机一起中断且不产出任何报告**。
    # 手动回滚路径（``cli/rollback.py``）一直传了 adapter，所以这条只在启用自动回滚
    # （``max_rollback_attempts > 0``）时才炸 —— 而那正是这个功能存在的意义。
    #         adapter = self._adapter
    #         if adapter is None:
    #             return self._transition(
    #                 task,
    #                 to_state=TaskFsmState.FAILED,
    #                 message="未绑定 Adapter，无法执行回滚（不尝试）",
    #                 error_code=ErrorCode.ROLLBACK_NO_ARTIFACT,
    #                 task_updates={"rollback_result": RollbackResult.NOT_ATTEMPTED},
    #             )
    #         manager = RollbackManager(
    #             layout=self._require_layout(), settings=self._settings, adapter=adapter
    #         )
    #         decision = manager.decide(task=task, device=live, firmware=manifest)
    #         if not decision.is_success:
    #             return self._transition(
    #                 task,
    #                 to_state=TaskFsmState.FAILED,
    #                 message=f"不回滚（{decision.error_code.value if decision.error_code else 'UNKNOWN'}）：{decision.message}",
    #                 error_code=decision.error_code or ErrorCode.ROLLBACK_NO_ARTIFACT,
    #                 task_updates={"rollback_result": RollbackResult.NOT_ATTEMPTED},
    #             )

    #         path = _coerce_rollback_path(decision.payload.get("rollback_path"))
    #         task = self._transition(
    #             task,
    #             to_state=TaskFsmState.ROLLBACK_PRECHECK,
    #             message=f"回滚路径已选定：{path.value}",
    #             task_updates={
    #                 "rollback_path": path,
    #                 "rollback_version": decision.payload.get("rollback_version") or task.rollback_version,
    #                 "rollback_artifact": decision.payload.get("rollback_artifact") or task.rollback_artifact,
    #                 "rollback_attempt": task.rollback_attempt + 1,
    #             },
    #         )
    #         prechecked = manager.precheck(host=self._host, task=task, device=live, firmware=manifest)
    #         if not prechecked.is_success:
    #             return self._transition(
    #                 task,
    #                 to_state=TaskFsmState.ROLLBACK_FAILED,
    #                 message=f"回滚预检不通过：{prechecked.message}",
    #                 error_code=prechecked.error_code or ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 task_updates={"rollback_result": RollbackResult.FAILED},
    #             )

    #         task = self._transition(
    #             task, to_state=TaskFsmState.ROLLBACK_UPLOADING, message="重新上传回滚固件（§15.1 第 4 步）"
    #         )
    #         adapter = self._adapter
    #         if adapter is None:
    #             return self._transition(
    #                 task,
    #                 to_state=TaskFsmState.ROLLBACK_FAILED,
    #                 message="未绑定 Adapter，无法上传回滚固件",
    #                 error_code=ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 task_updates={"rollback_result": RollbackResult.FAILED},
    #             )
    #         uploaded = adapter.upload(live, manifest)
    #         if not uploaded.is_success:
    #             return self._transition(
    #                 task,
    #                 to_state=TaskFsmState.ROLLBACK_FAILED,
    #                 message=f"回滚固件上传失败：{uploaded.message}",
    #                 error_code=uploaded.error_code or ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 task_updates={"rollback_result": RollbackResult.FAILED},
    #             )

    #         task = self._transition(task, to_state=TaskFsmState.ROLLBACK_EXECUTING, message="执行回滚")
    #         self._emit(task, TaskEventName.ROLLBACK_COMMAND_SENT, message="回滚命令已下发")
    #         executed = manager.execute(
    #             job=self._job, host=self._host, task=task, device=live, firmware=manifest
    #         )
    #         if not executed.is_success:
    #             return self._transition(
    #                 task,
    #                 to_state=TaskFsmState.ROLLBACK_FAILED,
    #                 message=f"回滚执行失败：{executed.message}",
    #                 error_code=executed.error_code or ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 task_updates={"rollback_result": RollbackResult.FAILED},
    #             )

    #         task = self._transition(task, to_state=TaskFsmState.ROLLBACK_VERIFYING, message="验证回滚结果")
    #         verified = manager.verify(host=self._host, task=task, device=live, firmware=manifest)
    #         self._emit(
    #             task,
    #             TaskEventName.ROLLBACK_FINISHED,
    #             message=verified.message,
    #             error_code=verified.error_code,
    #         )
    #         if not verified.is_success:
    #             return self._transition(
    #                 task,
    #                 to_state=TaskFsmState.ROLLBACK_FAILED,
    #                 message=f"回滚验证失败（可能存在虚假回滚）：{verified.message}",
    #                 error_code=verified.error_code or ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 task_updates={"rollback_result": RollbackResult.FAILED},
    #             )
    #         return self._transition(
    #             task,
    #             to_state=TaskFsmState.ROLLBACK_SUCCESS,
    #             message="回滚成功（双条件：== original 且 != target）",
    #             task_updates={"rollback_result": RollbackResult.SUCCESS},
    #         )

    def _settle_final_state(self, task: UpgradeTask) -> UpgradeTask:
        """按 §13.3 映射表落 ``final_state``（互斥且必居其一）。"""
        if task.state not in TERMINAL_TASK_STATES:
            msg = f"{task.task_id}: 状态 {task.state.value} 非终态，不得落 final_state（§13.3）"
            raise FwManagerError(msg)
        if self._state is not None:
            return self._state.mark_final_state(task)
        from ..state.state_manager import StateManager

        return StateManager(repo=self._repo, settings=self._settings).mark_final_state(task)

    def settle_final(self, task: UpgradeTask) -> UpgradeTask:
        """公开的终态收口入口（**调用方已经自行转移过状态**时用）。

        编排层在主机屏障处会为"同主机其余设备"补一条终态（重启失败时全机一起判
        ``HOST_UNREACHABLE``），那条路径不经 :meth:`run` / :meth:`settle_crash`，
        需要一个公开且幂等的收口点。已落过 ``final_state`` 的 Task 原样返回 ——
        重复收口会撞 §13.3 的"必居其一"断言。
        """
        if task.final_state is not None:
            return task
        return self._settle_final_state(task)

    def _release_lock(self, task: UpgradeTask) -> None:
        """Task 终态（含 ABORTED / ROLLBACK_* / 异常退出）必须释放设备锁（幂等）。

        **"是不是我的锁"由 Python 比对，不交给远端 grep。** 此前写成
        ``grep -q "<job_id>:<task_id>" owner.meta``，而 ``owner.meta`` 里
        ``job_id`` 与 ``task_id`` 是两个独立字段，复合串在文件里根本不存在 ——
        grep 恒不命中，于是**成功刷完的设备锁永远不释放**：同一张卡的下一次升级
        会被自己的残锁判成 ``BLOCKED(LOCK_HELD)``。判据来自 :meth:`_read_lock_meta`
        （已解析好的字段），比对失败就一个字节都不动，避免误删他人刚抢到的锁。
        """
        # 先停续租线程：否则释放后它仍会往目录写 meta（写前核 nonce 虽能兜住，
        # 但"释放完还有线程在写"本身就是竞态窗口）。
        self._stop_lock_heartbeat()
        if not self._lock_acquired or self._executor is None:
            return
        #: 释放锁同样归 ``LOCK``：本方法在 ``run()`` 的 ``finally`` 里跑，此刻
        #: ``_stage`` 还停在最后一步（多数是 ``VERIFY``）—— 不置阶段就会把
        #: 「``rm -f …/owner.meta``」记成「校验版本」在做的事（见 :data:`TaskStage.LOCK`）。
        #: 放在幂等守卫**之后**：没有真锁要放时一条命令都不发，也就没有标签问题。
        self._stage = TaskStage.LOCK
        import shlex

        lock_dir = self._lock_path()
        meta_path = self._lock_dir_meta_path(lock_dir)
        try:
            holder = self._read_lock_meta()
            if not holder or holder.get("job_id") != self._job.job_id:
                # 锁已被他人接管（陈旧抢占）或根本不是我们的 —— 不碰。
                self._emit(
                    task,
                    TaskEventName.LOCK_RELEASED,
                    message=f"设备锁已不属本 Job，跳过释放（不误删他人锁）：{lock_dir}",
                )
                return
            # meta 删除与叶子目录删除要成功才算释放：rmdir 失败（目录里还有别的东西）
            # 会留下"无 meta 的孤儿锁"，属可回收孤儿，但必须在事件里说清。
            release = (
                f"rm -f {shlex.quote(meta_path)}; rmdir {shlex.quote(lock_dir)} 2>/dev/null; "
                f"if [ -d {shlex.quote(lock_dir)} ]; then echo __FW_UNLOCK_INCOMPLETE__; fi"
            )
            result = self._executor.run(f"{self._executor_prefix()}bash -c {shlex.quote(release)}")
            if "__FW_UNLOCK_INCOMPLETE__" in (result.stdout or ""):
                self._emit(
                    task,
                    TaskEventName.LOCK_RELEASED,
                    message=(
                        f"设备锁 owner.meta 已删除，但目录未删除（目录内有其它文件）：{lock_dir}"
                        "；该目录已无 meta，会被下一次获取按孤儿锁回收"
                    ),
                )
                return
            self._emit(task, TaskEventName.LOCK_RELEASED, message=f"已释放设备锁 {lock_dir}")
        except Exception:
            pass
        finally:
            self._lock_acquired = False

    # ==================================================================
    # 内部：设备锁续租（§16.1 第 3 条）
    # ==================================================================
    def _start_lock_heartbeat(self) -> None:
        """拉起设备锁续租线程（幂等，可重复调用）。

        为什么需要它：``heartbeat_at`` 曾只在取锁时写一次，而 ``lock.ttl`` 默认 60s ——
        一次 flash 轻易超过它，:meth:`_lock_is_stale` 于是把**健康**的锁判成陈旧，
        另一主控可直接抢占，双方同时刷同一张卡（砖卡，不可逆）。

        线程只做一件事：按 ``lock.heartbeat_interval`` 刷新同一份 meta 的
        ``heartbeat_at``（:meth:`_touch_lock_heartbeat`）。写前核对 ``nonce``，锁被
        接管后立即停手。下发命令与主线程共用**每连接命令锁**（见
        ``SSHManager.command_lock``），不会两个线程同时写同一个 paramiko channel。

        **续租本身不写日志，只有断掉时才告警一行**（见 :meth:`_lock_heartbeat_loop`）。
        """
        if self._lock_heartbeat is not None and self._lock_heartbeat.is_alive():
            return
        stop = threading.Event()
        thread = threading.Thread(
            target=self._lock_heartbeat_loop,
            args=(stop,),
            name=f"fw-lock-heartbeat-{self._host.id}",
            daemon=True,
        )
        self._lock_heartbeat_stop = stop
        self._lock_heartbeat = thread
        thread.start()

    def _stop_lock_heartbeat(self) -> None:
        """停续租线程并等它退出（幂等；未启动或已停时安全）。

        先清字段再 ``set()``：线程内部读的是字段，清空后它不会再进入新的一轮；
        有界 ``join`` 保证释放路径不被心跳命令拖住 —— 超时就让它作为守护线程自然退出，
        进程不会因此挂住。
        """
        stop = self._lock_heartbeat_stop
        thread = self._lock_heartbeat
        self._lock_heartbeat_stop = None
        self._lock_heartbeat = None
        if stop is not None:
            stop.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _lock_heartbeat_loop(self, stop: threading.Event) -> None:
        """续租循环：**静默续租**，只在断掉时告警一行，然后退出（**绝不冒泡**）。

        成功续租不落日志：心跳是平台的内部记账（与 ``run(record=False)`` 的 ``.rc``
        探测 / 增量 ``tail`` 同类），每 30s 记一条会把一次刷写的过程输出淹没 ——
        现场看到的是一屏「刷写固件 … 成功 · $ sudo -n bash -c 'if grep -qF …'」，
        反而看不出卡在哪一步（2026-10-26 现场反馈）。

        失败（锁易主 / 命令失败 / 线程异常）**必须留痕且只留一条**：续租一断，锁会在
        ``lock.ttl`` 后被判陈旧、可能被另一主控抢占 —— 这是"双写同一张卡"的唯一前兆。
        之后停止续租（不反复重试），由 :meth:`_lock_is_stale` 的保守口径与人工 /
        ``job recover`` 兜底。
        """
        interval = max(int(self._settings.lock.heartbeat_interval), 1)
        while not stop.wait(interval):
            if self._executor is None:
                return
            try:
                reason = self._touch_lock_heartbeat()
            except Exception as exc:
                reason = f"续租线程异常：{exc}"
            if not reason:
                continue
            self._report_lock_heartbeat_failure(reason)
            return

    def _touch_lock_heartbeat(self) -> str:
        """刷新 ``heartbeat_at``：成功返回空串，失败返回**原因**（供一行告警）。

        两个约束：

        1. **先写临时文件再 ``mv`` 原子替换**：直接 ``> owner.meta`` 会让并发读到的
           meta 短暂为空，读方据此判"无主"进而抢占 —— 正是要消灭的时序；
        2. ``grep -qF <nonce>`` 先核对归属：防止我们刷新了别人刚抢到的锁。

        **静默执行**（``record=False``）：续租是平台的内部记账，不是"对设备的一次
        操作"；每 30s 记一条会刷屏（见 :meth:`_lock_heartbeat_loop`）。失败由
        :meth:`_report_lock_heartbeat_failure` 单独报一行。
        """
        if self._executor is None:
            return "执行通道已关闭，无法续租设备锁"
        if not self._lock_nonce:
            return "持锁 nonce 缺失，无法核对锁归属"
        import shlex

        meta_path = self._lock_dir_meta_path(self._lock_path())
        tmp_path = f"{meta_path}.hb.{self._lock_nonce}"
        touch = (
            f"if grep -qF {shlex.quote(self._lock_nonce)} {shlex.quote(meta_path)} 2>/dev/null; then "
            f"if printf '%s\\n' {shlex.quote(self._lock_meta_text())} > {shlex.quote(tmp_path)} 2>/dev/null "
            f"&& mv -f {shlex.quote(tmp_path)} {shlex.quote(meta_path)} 2>/dev/null; "
            f"then echo __FW_HB_TOUCHED__; else rm -f {shlex.quote(tmp_path)} 2>/dev/null; fi; fi"
        )
        result = self._executor.run(
            f"{self._executor_prefix()}bash -c {shlex.quote(touch)}", record=False
        )
        if result.ok and "__FW_HB_TOUCHED__" in (result.stdout or ""):
            return ""
        # 三种失败必须分开说：锁已易主时**不再提 TTL** —— 锁都不归我们了，
        # "等它陈旧后可被抢占"这句话会误导现场去等一个与本次任务无关的窗口。
        if not result.ok:
            if result.timed_out:
                return (
                    "续租命令超时未返回；续租已停止，锁将在 TTL 后被判陈旧，"
                    "存在被另一主控抢占的风险"
                )
            code = result.error_code.value if result.error_code is not None else "未知错误"
            return (
                f"续租命令失败（{code}，退出码 {result.return_code}）；续租已停止，"
                "锁将在 TTL 后被判陈旧，存在被另一主控抢占的风险"
            )
        return "owner.meta 里的 nonce 已不是本任务（锁疑似被另一主控接管）；续租已停止"

    def _report_lock_heartbeat_failure(self, reason: str) -> None:
        """续租断掉 → 落**一行**告警（界面日志 + 设备日志），随后由调用方停止续租。

        为什么走远端命令观察点而不是 Task 事件：这是"平台上对目标机下发的一条命令
        失败了"，现场要看的正是时间、机器、设备与原因四件事；:meth:`_note_remote`
        会把这条记录同时送进界面日志（实时）与 ``host.log`` / ``<stage>.log``（审计）。

        告警自身抛异常一律吞掉：后台线程里没人接，不能让它影响释放锁的主流程。
        """
        from datetime import datetime, timezone

        from ..models.remote_event import RemoteRecord, RemoteRecordKind

        record = RemoteRecord(
            at=datetime.now(timezone.utc).isoformat(),
            kind=RemoteRecordKind.RUN,
            command=f"设备锁续租（{self._lock_path()}）",
            output="",
            error=redact(reason),
        )
        with contextlib.suppress(Exception):
            self._note_remote(record)

    def _verify_lock_ownership(self, attempts: int = 2) -> bool:
        """回读 ``owner.meta`` 的 ``nonce``，确认锁确实归本次持锁方（带一次重试）。

        取锁与抢占都必须在"写好 meta"之后回读一次：``mkdir`` 的原子性只保证
        "叶子目录只有一个赢家"，不保证"写进 meta 的那个赢家还是我"。读失败就重试
        一次，仍失败则按"没拿到锁"保守处理（宁可 BLOCKED，不可双持有）。
        """
        for _ in range(max(int(attempts), 1)):
            if self._read_lock_meta().get("nonce") == self._lock_nonce:
                return True
            time.sleep(0.2)
        return False

    # ==================================================================
    # 内部：状态转移与事件
    # ==================================================================
    def _transition(
        self,
        task: UpgradeTask,
        *,
        to_state: TaskFsmState,
        message: str = "",
        event: TaskEventName = TaskEventName.STATE_TRANSITION,
        error_code: ErrorCode | None = None,
        payload: dict[str, object] | None = None,
        device_update: Device | None = None,
        task_updates: dict[str, object] | None = None,
    ) -> UpgradeTask:
        """合法转移经 StateManager；同时把本阶段快照写回 Task。

        ``payload`` 是"执行期实测值"回填（目标版本、firmware_id / sha256、reboot 需求），
        与 ``device_update``（发现阶段实测设备）合并进同一次 ``model_copy``，
        避免多次写库与"快照半新半旧"的中间态。
        """
        updates: dict[str, object] = {}
        if device_update is not None:
            updates.update(
                {
                    "pci_address": device_update.pci_address,
                    "serial": device_update.serial,
                    "controller_alias": device_update.controller_index_raw,
                    "controller_mode": device_update.controller_mode,
                    "is_boot_device": device_update.is_boot_device,
                    "current_version": device_update.firmware_version,
                    "adapter": device_update.adapter,
                }
            )
        if payload:
            # ``reboot_required`` **刻意不在这个白名单里**：它只能由操作员在第 2 步的
            # 选择（计划条目 ``reboot_after_upgrade``）决定，由 ``build_tasks_from_plan``
            # 一次性盖章到 Task 上。放进 payload 会被执行期的每次转移用 Manifest 的值
            # 覆盖掉 —— 现场 JOB-20260924T113726 就是"选了不重启，刷完照样重启"，
            # 且库里 78/78 条 Task 的该字段恒为 1（从未保留过计划值）。
            for key in ("target_version", "firmware_id", "firmware_sha256"):
                if key in payload and payload[key] is not None:
                    updates[key] = payload[key]
        if task_updates:
            updates.update({key: value for key, value in task_updates.items() if value is not None})

        # 首次进入执行链路时记录 original_version 基准（回滚比对基线，§10.3 R29）。
        # 判据必须按组件取（见 :func:`firmware_baseline_missing`）：旧单值视图在
        # 多组件下是抛错，不是 ``None``。
        if updates.get("current_version") and firmware_baseline_missing(task):
            updates["original_version"] = updates["current_version"]

        # 旧单值组件键折进 components（唯一真源）。必须放在 original_version 基线逻辑
        # **之后**：那段读的是裸键 ``updates["current_version"]``，折进去就看不到了。
        route_legacy_component_keys(task, updates)

        # 组件化纠正（必须放在折叠**之后**）：``device_update`` 是发现期实测设备，
        # 各组件各自的实测版本要按组件取字段回填（CPLD 读 cpld_version）。只走旧单值键
        # 的话，单组件的"只升 CPLD" Task 会把固件版本写进 CPLD 的 current/original，
        # 而真正的 cpld_version 谁都看不到 —— 校验阶段随即以「实测 未知」收场
        # （2026-10-16 现场 JOB-20261016T060701）。
        if device_update is not None and task.components:
            scoped = updates.get("components")
            components = scoped if isinstance(scoped, tuple) else task.components
            updates["components"] = apply_device_versions(components, device_update)

        prepared = task.model_copy(update=updates) if updates else task
        if self._state is None:
            # 无 StateManager（纯逻辑单测 / 预演）：**仍须过 FSM 校验**，只是不落库。
            # 校验不能因"没接数据库"而消失 —— 否则单测通过、生产才炸，护栏形同虚设。
            assert_transition(prepared.state, TaskFsmState(to_state))
            return prepared.model_copy(update={"state": TaskFsmState(to_state)})
        return self._state.transition(
            prepared,
            to_state=to_state,
            event_name=event,
            message=message,
            error_code=error_code,
        )

    def _emit(
        self,
        task: UpgradeTask,
        name: TaskEventName,
        *,
        message: str = "",
        error_code: ErrorCode | None = None,
        task_updates: dict[str, object] | None = None,
    ) -> UpgradeTask:
        """落一条**非状态转移**事件（关键事件点，§15.2）。

        不推进状态，仅追加审计记录 —— 这些点在断点恢复时是必读锚点
        （``UPGRADE_COMMAND_SENT`` / ``UPGRADE_FINISHED`` / ``ROLLBACK_*``）。

        **必须把返回值当作新 Task 继续往下传**（调用方写 ``task = self._emit(...)``）：
        ``task_updates`` 已写进库里那一行，但调用方手里的 ``task`` 仍是旧对象。若丢弃
        返回值、随后又用旧 ``task`` 走 :meth:`_transition`，下一次落库会把这次更新
        **覆盖回旧值** —— 数据转一圈又回到原点（重启风险升 ``high`` 就死于此：库里刚写过
        ``high``，紧接着 REBOOTING 那跳又写回 ``medium``）。
        """
        current = self._normalize_updates(task, task_updates)
        if self._state is None:
            return current
        event = self._state.build_event(current, name=name, message=message, error_code=error_code)
        if task_updates:
            # Task 行更新与事件**同一次事务**（与 ``transition`` 的缺陷 1 修复同口径）：
            # 旧路径两次 commit，多主机并发时既多排一个写事务，也留出"行已改、
            # 事件还没到"的中间态；单事务写入碰撞重试口径与 ``append_event`` 一致。
            self._state.repo.save_task_with_event(current, event)
        else:
            self._state.append_event(event)
        return current

    @staticmethod
    def _normalize_updates(
        task: UpgradeTask, task_updates: dict[str, object] | None
    ) -> UpgradeTask:
        """``model_copy(update=...)`` **不做字段校验**（pydantic v2 已实证）：塞进去的裸串
        会原样成为字段值，随后 ``task.risk_level.value`` 在落库/展示处抛
        ``AttributeError``。这里把已知的枚举字段（``risk_level``；``rollback_path`` 另由
        :func:`_coerce_rollback_path` 归一）收敛成枚举成员，让裸串在执行链路上就爆成可归因的
        ``ValueError``，而不是拖到写 SQLite 时才以 ``AttributeError`` 击穿收口。
        """
        if not task_updates:
            return task
        updates = dict(task_updates)
        target = updates.get("risk_level")
        if target is not None and not isinstance(target, RiskLevel):
            updates["risk_level"] = RiskLevel(target)
        # 旧单值组件键折进 components（唯一真源，与 _transition 共用一份实现）。
        route_legacy_component_keys(task, updates)
        return task.model_copy(update=updates)

    def _fail_post_flash(self, task: UpgradeTask, code: ErrorCode, message: str) -> UpgradeTask:
        """越过 FLASH_BOUNDARY 后的 flash 失败统一出口 → ``UPGRADE_FAILED``（非终态）。

        **为什么所有 flash 失败都只落 ``UPGRADE_FAILED``**（即使错误码是
        ``DEVICE_LOST`` / ``HOST_UNREACHABLE``）：§14 的转移表里
        ``UPGRADING`` 的失败出边**只有一条** ``→ UPGRADE_FAILED``；
        ``DEVICE_LOST`` 只能由 ``DEVICE_LOST_PROBE`` 到达，
        ``HOST_UNREACHABLE`` 只由 ``REBOOTING`` / ``WAIT_REBOOT`` / ``RECONNECT`` 到达。
        这不是束缚而是正确设计：**设备是否真的丢了、主机是否真的失联，
        必须由后续的探测/重连环节用证据判定**，而不是在这一步凭一个返回码就下终局结论。
        ``UPGRADE_FAILED`` 之后按**自动回滚是否开启**分流（:meth:`_settle_upgrade_failure`）：
        开启时进 ``ROLLBACK_DECISION``，回滚链路会先行做设备存在性与连通性判定
        （§17.2 预检），届时才可能合法地落到丢失/失联终态；关闭（默认）时直接落
        ``FAILED``，**保留本方法的错误码与消息**作为失败归因。
        """
        if ERROR_CODES.get(code) is not None and ERROR_CODES[code].pre_flash:
            # 错误码自述"只可能发生在 flash 之前"，出现在此处说明上游归因有误：
            # 仍落 UPGRADE_FAILED（唯一合法出边），但把矛盾写进消息便于定位。
            message = f"{message}（注意：{code.value} 声明为 flash 前错误码，此处出现属归因异常）"
        return self._transition(
            task, to_state=TaskFsmState.UPGRADE_FAILED, message=message, error_code=code
        )

    def _settle_dry_run(self, task: UpgradeTask) -> UpgradeTask:
        """dry-run 收束：不越界、不刷写，落 ``BLOCKED``（§21 / §13.3）。

        **为什么是 BLOCKED 而不是 SUCCESS / ABORTED / CANCELLED**（三选一的推理）：

        * ``SUCCESS`` 会把它冒充成"升级成功"，直接污染升级成功计数；
        * ``ABORTED`` 的语义是"flash 前**失败**"（§13.3），而 dry-run 并没有失败；
        * ``CANCELLED`` 在 §14 转移表里**只允许从 ``PENDING`` 进入**（"取消只在 Task
          边界生效"），本方法执行时已走过 BACKUP，强行落它属非法转移。

        因此落 ``BLOCKED`` —— §13.3 对它的定义是"预检查阻断，**不执行升级**"，
        恰好描述"演练到此为止、升级未被执行"。报告里它单独成
        ``Blocked`` 一行，既不计成功也不计失败，且守恒（必居其一）。

        注意：dry-run 的分界点是 **Backup 之后**（§21），因此设备锁已获取、
        只读快照已落盘 —— 这些产物正是演练的价值所在（"上线前风险确认"）。

        进入时状态是 ``BACKUP``（:meth:`_backup` 已把它推进到 ``UPLOADING``，
        而 ``UPLOADING → BLOCKED`` 是转移表里专门为演练保留的边）。
        """
        return self._transition(
            task,
            to_state=TaskFsmState.BLOCKED,
            message=(
                "dry-run：已完成 Discover → Match → Plan → Preflight → Backup(只读)，"
                "按演练范围跳过 Upload / Upgrade / Reboot（设备未被写操作触碰）"
            ),
        )

    # ==================================================================
    # 内部：资源装配
    # ==================================================================
    def _ensure_ssh(self, *, reconnect: bool = False) -> AdapterResult:
        """建立（或重建）SSH / Executor / Adapter 与执行期上下文。"""
        from ...adapters.base import AdapterContext
        from ...core.models.adapter_result import AdapterResult
        from ...transport.executor import RemoteExecutor
        from ...transport.ssh import SSHManager

        # ``is_connected()`` 是**方法**：此前漏了括号，绑定方法恒为真 → 复用分支恒命中，
        # 断掉的连接永远不会重建（且它现在真的探测 transport 活性，不只是"有没有 client"）。
        if self._ssh is not None:
            if not reconnect and self._ssh.is_connected():
                return AdapterResult.ok(message="SSH 复用现有连接")
            # 重建或连接已死：旧会话必须显式关闭，否则每重连一次泄漏一条 SSH 会话。
            self._ssh.close()
            self._ssh = None
            self._adapter = None

        try:
            ssh = SSHManager(self._host, self._settings)
        except Exception as exc:
            return AdapterResult.blocked(ErrorCode.AUTH_FAILED, f"无法构造 SSH 会话：{exc}")
        connected = ssh.connect()
        if not connected.is_success:
            ssh.close()
            return connected
        self._ssh = ssh
        # 观察点走**构造参数**注入，不去戳私有属性：``run / submit / poll / tail``
        # 四条出口都能被它覆盖，而这是查看"这台机器上执行了什么"的唯一来源。
        self._executor = RemoteExecutor(ssh, self._settings, on_command=self._note_remote)

        adapter_name = (self._live_device or self._device).adapter
        if adapter_name:
            built = self._build_adapter(adapter_name)
            if built is None:
                return AdapterResult.blocked(
                    ErrorCode.TOOL_MISSING, _adapter_unavailable_reason(adapter_name)
                )
            # 同主机固件复用：把"本机已上传过的同固件远端路径"接到 Adapter 的钩子上，
            # 由它实测哈希后远端复制（省一次真实传输，见
            # ``DeviceAdapter._try_reuse_remote_firmware``）。绑定放在上传那一刻
            # （``_upload_and_verify``）而不是这里：那时才拿得到 Manifest。
            context = AdapterContext.build(
                layout=self._layout, job_id=self._job.job_id, task_id=self._current_task_id
            )
            product, table_problem = self._product_row()
            built.bind_context(
                context.bind(
                    flash_command=product.upgrade_command if product else "",
                    cpld_flash_command=product.cpld_upgrade_command if product else "",
                )
            )
            self._flash_notice = table_problem or self._flash_source(built, product)
            self._adapter = built
        return AdapterResult.ok(message="执行通道就绪")

    def _product_row(self) -> tuple[ProductModel | None, str | None]:
        """按本设备身份在产品表里找那一行，返回 ``(产品行, 表本身的问题)``。

        找哪一行用 :meth:`ProductCatalog.find_device_product` —— 与扫描/计划页同一
        口径（PCI ID 优先、型号字符串兜底），否则会出现"界面上匹配的是 A 型号、
        刷写时取的却是 B 型号命令"的两套结论。

        **为什么每次重建 Adapter 都重读一次表**：文件只有几百字节，而"用户改了
        ``upgrade_command``、重启后重连仍按旧命令刷"是事后查不出来的错 ——
        读表成本可忽略，缓存却会过期。表读不出（格式坏、权限、不存在）不阻断刷写：
        退回 Adapter 内置模板，但把原因留在 :attr:`_flash_notice` 里供事件告知。
        """
        if self._products_path is None:
            return None, None
        from ...catalog import load_catalog

        device = self._live_device or self._device
        try:
            catalog = load_catalog(self._products_path)
        except Exception as exc:
            return None, f"产品表读取失败，本设备按 Adapter 内置模板刷写：{exc}"
        product = catalog.find_device_product(
            vendor=device.vendor,
            model=device.model,
            pci_vendor_id=device.pci_vendor_id,
            pci_device_id=device.pci_device_id,
        )
        if product is not None:
            return product, None
        # 没命中任何行而表里有坏行：这两件事必须一并说 ——
        # "那行因 upgrade_command 写错被整个跳过"与"根本没这个型号"在现场看不出差别，
        # 而前者意味着用户改的命令根本没生效。
        if catalog.problems:
            return None, (
                "产品表未命中本设备且该表有未解决的行问题（本设备按内置模板刷写）："
                + "；".join(catalog.problems[:3])
            )
        return None, None

    @staticmethod
    def _flash_source(adapter: DeviceAdapter, product: ProductModel | None) -> str | None:
        """把"本次 flash 到底用了谁的命令"说成一句人话（事件与日志留痕）。

        采用与未采用都必须开口：静默退回内置模板会让用户改了表却看不出效果，
        而判定结论只能来自 Adapter 自己的 :meth:`DeviceAdapter.flash_command_rejected`
        —— Core 不重算一遍校验规则，两边才不会算出两套结论。
        """
        if product is None or not product.upgrade_command:
            return None
        reason = adapter.flash_command_rejected()
        if reason:
            return f"产品表 {product.label} 的 upgrade_command 未采用（{reason}），按内置模板刷写"
        return f"flash 命令取自产品表 {product.label}：{product.upgrade_command}"

    def _build_adapter(self, adapter_name: str):
        from ...adapters.registry import get_adapter
        from ...transport.sftp import SFTPManager

        if self._ssh is None or self._executor is None:  # pragma: no cover - 调用前已建立
            return None
        try:
            adapter_cls = get_adapter(adapter_name)
            sftp = SFTPManager(self._ssh, self._settings)
            return adapter_cls(
                ssh=self._ssh, sftp=sftp, executor=self._executor, settings=self._settings
            )
        except Exception:
            return None

    def _close_transport(self) -> None:
        # 兜底：异常路径没走到 ``_release_lock`` 时也不能留下续租线程 —— 它会一直
        # 往目标机写 meta，而 ``self._ssh`` 已被关掉，必然一路失败刷屏。
        self._stop_lock_heartbeat()
        if self._ssh is not None:
            with contextlib.suppress(Exception):  # 关闭异常不掩盖业务结论
                self._ssh.close()
            self._ssh = None
        self._executor = None
        self._adapter = None

    def close(self) -> None:
        """释放执行期资源（SSH 会话 / Executor / Adapter）。

        ``run()`` 自己在 ``finally`` 里会调 :meth:`_close_transport`，但**主机级重启
        走的是另一条路径**（``run_host_reboot`` / ``continue_after_reboot``，在
        ``run()`` 之外）—— 那条路径没有 ``finally`` 兜底，会话会一直挂着。
        编排层现在为**每台设备**各建一个 Runner 做重启后的收尾校验
        （见 ``JobOrchestrator._reboot_host``），故必须有一个公开的收口入口，
        否则一次 100 台 × 4 设备的 Job 会泄漏几百条 SSH 会话。
        """
        self._close_transport()

    # ==================================================================
    # 升级成功后的善后：删除目标机上本次任务留下的传送文件
    # ==================================================================
    def cleanup_remote_work_dirs(self, tasks: list[UpgradeTask]) -> None:
        """**升级成功后的善后**：删除本主机上这些 Task 留在目标机的传送文件（§18）。

        ``<remote_work_dir>/<job_id>/<task_id>/`` 里放着本次上传的固件/CPLD 镜像与备份期
        转储的运行固件；升级成功后它们再无用途，留在目标机 ``/tmp`` 只会被现场当成
        "工具没清干净"（用户口径：升级成功后自动清理，无感知）。

        **由编排层在 Job 收尾统一调用**，不是某个 Task 一成功就删：同一主机多张同型号卡
        共用同一份远端镜像，删早了会让后续卡片的复用（实测哈希）必然失败、退化成每张卡
        重传一遍 —— 清理不能把刻意的提速优化一并清掉。

        实现上不复用 ``self._ssh``：本方法在 Job 收尾被调用时，执行会话早已关闭；自己开一条
        短会话、删完即关，语义最清楚。整段**绝不抛异常、绝不改 Task 状态** —— 升级已经成功，
        善后失败不能反过来影响结论（用户口径：无感知）。
        """
        if self._layout is None or not tasks:
            return
        from ...transport.sftp import SFTPManager
        from ...transport.ssh import SSHManager

        def _note(task: UpgradeTask, message: str) -> None:
            # 审计是旁路：事件落库失败也绝不能反噬升级结论。
            with contextlib.suppress(Exception):
                self._emit(task, TaskEventName.REMOTE_CLEANUP, message=message)

        ssh = None
        try:
            ssh = SSHManager(self._host, self._settings)
            connected = ssh.connect()
            if not connected.is_success:
                note = f"传送文件清理跳过：目标机未连上（{redact(connected.message)}）"
                for task in tasks:
                    _note(task, note)
                return
            sftp = SFTPManager(ssh, self._settings)
            job_root = self._layout.remote_job_dir(self._job.job_id)
            # 白名单根取 **Job 目录**（任务目录是它的子目录）：``cleanup_remote`` 的严格口径
            # 要求被删路径落在根**之内**，把根设成任务目录自身会被自拒（见 sftp.cleanup_remote）。
            sftp.set_whitelist_root(job_root)
            for task in tasks:
                try:
                    remote_dir = self._layout.remote_work_dir(self._job.job_id, task.task_id)
                except Exception:
                    continue
                removed = sftp.cleanup_remote(remote_dir)
                message = (
                    f"已清理目标机上的传送文件：{remote_dir}"
                    if removed.is_success
                    else f"传送文件清理未完成（不影响升级结果）："
                    f"{remote_dir}（{redact(removed.message)}）"
                )
                _note(task, message)
            # 成功目录全部删净后，顺手收掉空的 Job 目录；只要还有失败目录残留，``rmdir``
            # 就失败且一个字节都不动（见 :meth:`SFTPManager.remove_empty_dir`）。
            sftp.remove_empty_dir(job_root)
        except Exception as exc:
            note = f"传送文件清理未完成（不影响升级结果）：{redact(str(exc))}"
            for task in tasks:
                _note(task, note)
        finally:
            if ssh is not None:
                with contextlib.suppress(Exception):
                    ssh.close()

    def _mark_component(
        self, task: UpgradeTask, component: Component, **fields: object
    ) -> UpgradeTask:
        """把某个组件的运行期留痕写回 ``task.components``（组件级事实的唯一存放处）。

        按组件**定向**更新，不碰其它组件 —— 与 :func:`route_legacy_component_keys` 的
        「多组件下不能猜」是同一条纪律：这里调用方已经指明了组件，所以是精确写。
        """
        if not task.components:
            return task
        updated = tuple(
            item.model_copy(update=fields) if item.component is component else item
            for item in task.components
        )
        return task.model_copy(update={"components": updated})

    def _component_specs(
        self, task: UpgradeTask | None
    ) -> tuple[tuple[Component, str | None], ...]:
        """本 Task 要处理的组件与各自锁定的 ``manifest_id``，按执行顺序。

        优先级与 :meth:`_ensure_manifest` 同源：任务（更近，执行期实测）→ 计划条目。
        两者都没带组件信息时退回**历史单值口径**（一个 FIRMWARE）—— 2026-10-15 之前
        落盘的计划条目与库里的 Task 都走这一支，行为必须逐字不变。
        """
        source: tuple[tuple[Component, str | None], ...] = ()
        if task is not None and task.components:
            source = tuple((item.component, item.manifest_id) for item in task.components)
        elif self._entry is not None and self._entry.components:
            source = tuple((item.component, item.manifest_id) for item in self._entry.components)
        if source:
            return tuple(sorted(source, key=lambda pair: COMPONENT_ORDER.index(pair[0])))
        locked = self._entry_firmware_id()
        return ((Component.FIRMWARE, locked),)

    def _entry_firmware_id(self) -> str | None:
        """计划条目点名的 `manifest_id`（历史单值口径；组件化后由 `components` 承担）。

        0 组件的条目上单值视图恒为 ``None``（见 ``UpgradePlanEntry._sole_component``），
        多组件则**会抛** —— 但那条路径在 :meth:`_component_specs` 里已经被 ``components``
        分支接走，走不到这里。
        """
        if self._entry is None:
            return None
        if not self._entry.components:
            return None
        item = self._entry.components[0] if len(self._entry.components) == 1 else None
        return item.manifest_id if item is not None else None

    def _resolve_component_manifests(
        self, task: UpgradeTask | None = None
    ) -> tuple[tuple[Component, FirmwareManifest], ...]:
        """本 Task 每个组件各自锁定的 Manifest，按执行顺序（CPLD → 固件）。

        **为什么要有这一步**：组件同升时一个 Task 有两份包 —— 上传要两份都送，刷写要按
        顺序各刷一次。而 ``_manifest`` 是**单值**，它只够描述「主体那一份」。

        解析优先级（与 :meth:`_ensure_manifest` 逐条同源，只是按组件各做一次）：

        ① 任务 / 计划条目点名的 ``manifest_id`` —— 最精确，且是执行期一致性的锚；
        ② 退回 :class:`Matcher` 对**现测设备**做匹配，但**按组件分区**（``component=``）：
           同卡同时有固件包与 CPLD 包时，不分区会判成歧义；
        ③ 该组件解析不出（无命中 / 歧义 / 仓库不可读）→ **跳过它**，由调用方按
           fail-closed 处置。**绝不猜**。
        """
        if self._component_cache:
            return self._component_cache
        specs = self._component_specs(task)
        manifests = self._load_manifests()
        by_id = {item.id: item for item in manifests}
        resolved: list[tuple[Component, FirmwareManifest]] = []
        for component, manifest_id in specs:
            # ① 任务 / 条目点名的 manifest_id（最精确）
            found = by_id.get(manifest_id) if manifest_id else None
            # ② 已经绑定的那一份（``_match`` 的产物、或续跑路径的补绑定）直接复用 ——
            #    仓库此刻读不到也必须作答：绑定的就是计划里锁过的那份包。
            if (
                found is None
                and self._manifest is not None
                and self._manifest.component is component
            ):
                found = self._manifest
            # ③ 退回按组件分区的匹配（歧义 / 无命中一律跳过该组件，**不猜**）
            if found is None and manifests:
                from ..matcher.matcher import Matcher, MatchOutcome

                live = self._live_device or self._device
                result = Matcher(manifests, component=component).match(live)
                if result.outcome is MatchOutcome.UNIQUE:
                    found = result.manifest
            if found is not None:
                resolved.append((component, found))
        self._component_cache = tuple(resolved)
        return self._component_cache

    def _load_manifests(self) -> tuple[FirmwareManifest, ...]:
        if self._firmware_repo is not None:
            return self._firmware_repo.load_all()
        if self._repo is not None:
            stored = self._repo.all_devices()
            del stored  # 兼容旧接口：设备表不含 Manifest，仓库缺失即无匹配
        return ()

    def _ensure_manifest(self) -> FirmwareManifest | None:
        """确保本 Task 的 Manifest 已绑定；未绑定时**现场解析一次**（结果缓存）。

        **为什么必须有这一步**：``self._manifest`` 只在 :meth:`_match` 里赋值，而
        ``_match`` 只属于 ``run()`` 的前半段。主机级重启发生在 ``run()`` **之外**，
        由编排层用**新建的** Runner 走 :meth:`continue_after_reboot`
        （见 ``JobOrchestrator._reboot_hosts_after_upgrade``：它调 ``_make_runner``
        造一个全新实例）—— 那条路径不重跑 ``match``，于是新 Runner 的
        ``_manifest`` 恒为 ``None``。

        真实事故（``JOB-20260924T090739-GERRY-PC-001``，srv-003 两张 Linkdata
        2230-18i）：重启后进 :meth:`_verify` 的第一件事就是 ``manifest is None``
        → ``VERIFY_VERSION_MISMATCH / 未绑定 Manifest`` → 两个 Task 双双失败，
        **而设备其实已经刷成目标版本**。任何需要重启激活的 Job 都会 100% 撞上它，
        因为"需要重启"正是"要新建 Runner 续跑"的充要条件。

        解析优先级（与 §2.2 一致，逐级收窄）：

        1. 计划条目点名的 ``firmware_id`` —— GUI 是用户点名目标版本，最精确；
        2. 退回 :class:`Matcher` 对**现测设备**做优先级级联匹配（歧义 / 无命中
           一律返回 ``None``，**不猜**）。

        解析失败（仓库不可读、无命中、歧义）仍返回 ``None``，由调用方按 fail-closed
        处理 —— 这一步只补"绑定丢了"，绝不放松任何判据。
        """
        if self._manifest is not None:
            return self._manifest
        # 解析口径只有一份：:meth:`_resolve_component_manifests`。这里只是从中挑出
        # **主体那一份**给既有的单值阶段（预检 / 校验 / 命令来源告警）用。
        #
        # 曾经这里自己读 `self._entry.firmware_id` —— 组件化之后那条路有两个坑：
        # ① 双组件条目上它是派生视图，读一下**就抛**；② 它不知道 `component` 分区，
        # 同卡有固件包与 CPLD 包时会判成歧义。两坑都随这次委托一并消失。
        targets = self._resolve_component_manifests()
        if not targets:
            return None
        subject = next(
            (item for component, item in targets if component is Component.FIRMWARE),
            targets[0][1],
        )
        self._manifest = subject
        return subject

    def _repo_file_sha256(self, manifest: FirmwareManifest | None) -> str | None:
        if manifest is None or self._firmware_repo is None:
            return None
        try:
            return self._firmware_repo.file_sha256(manifest)
        except Exception:
            return None

    def _build_preflight_engine(
        self, manifests: tuple[FirmwareManifest, ...] = ()
    ) -> PreflightEngine:
        """构造预检引擎：**逐组件**注入该组件包的绝对路径。

        同升时一个 Task 有两份包，而注入路径曾经只有一个 —— 拿主体那份去核 CPLD 的
        哈希，等于"用固件的文件判 CPLD"（必然误报）。路径的权威仍在 Repository
        （含 §18 的越界防护），本方法只负责按组件取回。
        """
        from ..preflight.checks import PreflightEngine

        firmware_paths: dict[Component, Path] = {}
        rollback_path: Path | None = None
        if self._firmware_repo is not None:
            for manifest in manifests:
                try:
                    firmware_paths[manifest.component] = self._firmware_repo.locate(manifest)
                except Exception:
                    continue  # 解析不出该组件：预检的 firmware_exists 会点名报出，不猜路径
            subject = next(
                (item for item in manifests if item.component is Component.FIRMWARE),
                manifests[0] if manifests else None,
            )
            if subject is not None:
                try:
                    rollback_path = self._firmware_repo.rollback_image(subject)
                except Exception:
                    rollback_path = None
        return PreflightEngine(
            settings=self._settings,
            layout=self._layout,
            repository=self._repo,
            executor=self._executor,
            firmware_paths=firmware_paths,
            rollback_image_path=rollback_path,
            # 本设备即将使用的 Adapter 与产品表那一行：预检据此判定
            # "产品表的 upgrade_command 在这一实现里会不会被某条下发点绕过"
            # （见 ``PreflightEngine._check_product_command``）。
            adapter=self._adapter,
            product=self._product_row()[0],
            # 主机级只读事实（磁盘余量 / 工具探测结论）：同主机多卡的预检共享一份，
            # 老路径是每张卡各探一遍（见 ``PreflightEngine`` 的 ``host_facts``）。
            host_facts=self._preflight_facts,
        )

    def _build_backup_manager(self) -> BackupManager:
        """备份编排器 —— 必须把**本设备的 Adapter** 一起注入。

        产物由 Adapter 生成，Manager 只负责校验与登记。早期版本漏传 ``adapter``，
        于是没有任何东西去写 ``config.txt``，每一次备份都判 ``BACKUP_FAILED`` ——
        真机上表现为"一键升级刚过设备锁就 BLOCKED"，设备一次都没被刷过。
        """
        from ...transport.sftp import SFTPManager
        from ..backup.manager import BackupManager

        sftp = SFTPManager(self._ssh, self._settings) if self._ssh is not None else None
        return BackupManager(
            layout=self._require_layout(),
            settings=self._settings,
            ssh=self._ssh,
            sftp=sftp,
            adapter=self._adapter,
        )

    def _refresh_until_ready(self, task: UpgradeTask) -> Device | None:
        """重发现读版本；遇"设备未就绪（show 退出码非 0 / 版本读不到）"在有限窗口内重试。

        带 ``resetnow`` 的刷写后，厂商 ``show`` 会撞上"驱动未就绪（退出码非 0、ioctl
        失败、回显全 ``-``）"的暂态，几秒到几十秒后自愈。一次读不到就判
        ``VERIFY_VERSION_MISMATCH`` 会把一次成功的升级误杀（现场：sxe2cli）。

        **所有适配器共用**：判据是"版本读不读得到"（:func:`_device_version_readable`），
        不依赖厂商具体的退出码/错误文本。读到版本即提前返回；最多重试
        :data:`POST_FLASH_VERIFY_RETRY_ROUNDS` 轮、每轮前等
        :data:`POST_FLASH_VERIFY_RETRY_INTERVAL_SECONDS` 秒（受总超时 ``self._deadline`` 约束）。
        轮数用尽仍读不到时，返回最后一次结果（多半是 None），由调用方退回快照、
        由验证引擎按其它判据 fail-closed —— 既不把暂态误杀，也不把"真读不到"放过。
        """
        refreshed = self._refresh_live_device()
        if _device_version_readable(refreshed) or POST_FLASH_VERIFY_RETRY_ROUNDS <= 0:
            return refreshed
        for attempt in range(1, POST_FLASH_VERIFY_RETRY_ROUNDS + 1):
            wait = float(POST_FLASH_VERIFY_RETRY_INTERVAL_SECONDS)
            if self._deadline is not None:
                wait = min(wait, max(0.0, self._deadline - time.monotonic()))
            self._emit(
                task,
                TaskEventName.VERIFY_RETRY,
                message=(
                    f"设备未就绪（show 退出码非 0 / 版本读不到），等 {wait:.0f}s 后重读版本"
                    f"（第 {attempt}/{POST_FLASH_VERIFY_RETRY_ROUNDS} 轮）"
                ),
            )
            if wait > 0:
                time.sleep(wait)
            refreshed = self._refresh_live_device()
            if _device_version_readable(refreshed):
                return refreshed
            # 已越过总截止时间就不再无谓重试（下一轮也只会睡 0s，白白多跑一次 show）。
            if self._deadline is not None and time.monotonic() >= self._deadline:
                break
        return refreshed

    def _refresh_live_device(self) -> Device | None:
        """定向重发现本设备，返回**最新**快照；失败返回 ``None``（不抛）。

        为什么不用 ``self._live_device``：那是 flash 之前的快照，整轮执行都不更新，
        而验证判据"版本"正是从它读的。重发现按本设备的 Adapter 收窄范围
        （:meth:`_run_discovery`，窄扫未命中会退回全量）。

        **定位必须按稳定身份，不能只比 ``device_id``**：计划里那台的名字可能
        **没有** serial 后缀（早期扫描读不到序列号，``upsert_devices`` 按
        ``(host_id, pci_address)`` 沿用了旧名），而执行期发现派生的名字**带**后缀
        —— 只比名字会把同一张卡判成"设备不存在"，验证随即退回刷写前快照，把一次
        成功的升级报成版本不匹配（现场 2026-10-22：设备已到 2.10.0.7，却报
        "实测 2.8.0.2 ≠ 目标 2.10.0.7"）。故复用 :func:`_match_live_device`
        （``device_id`` → BDF → serial），与 :meth:`_discover` 同一口径。

        **观察点必须接上**（``_run_discovery`` 内即 ``on_command=self._note_remote``）：
        这一步下发的正是
        "升级后重新读一遍固件版本"那几条厂商命令 —— 不接观察点，它们在设备日志里
        **一条都不出现**，现场只看得到刷写前那条 ``lspci -nnD``，于是以为
        "版本校验是靠 lspci 做的"（V1.13 现场反馈）。判据：
        ``verify.log`` 里必须能看到刷写后的 ``storcli64 /c1 show all``。
        """
        planned = self._live_device or self._device
        if planned is None:
            return None
        if not (planned.device_id or planned.pci_address or planned.serial):
            # 三者皆缺 = 没有任何稳定身份可比对（禁止退回逻辑索引 c0/c1，§8 R1）。
            return None
        try:
            found = self._run_discovery()
        except Exception:
            return None
        if not found.is_success:
            return None
        refreshed = _match_live_device(planned, list(found.payload.get("devices", [])))
        if refreshed is None:
            return None
        # 只更新本对象持有的引用；**不写库**——执行期写设备表会与并行主机争锁（§23），
        # 且"设备快照"的权威入库点在发现/计划阶段。
        self._live_device = refreshed
        return refreshed

    def _build_verify_engine(self) -> VerifyEngine:
        """验证引擎 —— **必须注入 adapter_factory**，否则配置漂移比对整段失效。

        ``VerifyEngine`` 接受 ``adapter_factory`` 就是为这一步准备的：没有它，
        :meth:`_compare_configuration` 直接返回"跳过配置比对"，于是升级后的
        配置漂移（§12 明确要求检测）永远查不出来。这里给的工厂忽略入参、返回
        本 Task 已在用的那个 Adapter 实例 —— 验证与刷写必须是**同一个**会话上下文
        （``AdapterContext`` 里绑着 layout/job/task 与备份目录）。
        """
        from ..verify.verifier import VerifyEngine

        return VerifyEngine(settings=self._settings, adapter_factory=lambda _task: self._adapter)

    def _load_backup(self) -> BackupSet:
        live = self._live_device or self._device
        manager = self._build_backup_manager()
        return manager.load(
            job_id=self._job.job_id, host_id=self._host.id, device_id=live.device_id or ""
        )

    def _require_layout(self) -> Layout:
        """取主控布局；缺失即 fail-fast。

        为什么不允许"兜底一个默认 Layout"： ``Layout`` 是主控产物路径的**唯一权威**
        （§18 第 6 条）。凭空造一个默认根会把备份、日志、锁写到非预期位置，
        而这类错误在升级当天才会暴露 —— 宁可在此处直接失败。
        """
        if self._layout is None:
            msg = "TaskRunner 未注入 Layout：主控产物路径无权威来源，拒绝执行（§18 第 6 条）"
            raise FwManagerError(msg)
        return self._layout

    def _apply_preflight_report(
        self,
        task: UpgradeTask,
        report: PreflightReport,
        forced: frozenset[ErrorCode],
    ) -> UpgradeTask:
        """按预检分组结论推进：通过 → ACQUIRE_LOCK；失败 → BLOCKED（含超时）。

        ``forced`` 只用于**提示**；真正的留痕（``forced`` / ``force_reason`` /
        ``forced_by``）取自 Job 的 ``force_overrides[]`` —— 那才是 CLI 记录下的
        用户原话与操作人（§17.1"必须留痕"）。用调用点传入的裸错误码集合来填痕
        会丢掉 ``--reason`` 原文，等于留痕留了个空壳。
        """
        self._emit(task, TaskEventName.PREFLIGHT_RESULT, message=report.describe())
        if report.blocked:
            codes = sorted(item.error_code.value for item in report.all_failures)
            first = (
                report.all_failures[0].error_code
                if report.all_failures
                else ErrorCode.TASK_CONFLICT
            )
            return self._transition(
                task,
                to_state=TaskFsmState.BLOCKED,
                message=f"预检未通过（{', '.join(codes)}）：{report.describe()}",
                error_code=first,
            )
        # 软阻断被覆盖：从 Job 留痕中取原文与操作人（§17.1 双留痕之"Job 侧"）
        live = self._live_device or self._device
        applied = [
            override
            for override in self._job.device_force_overrides(live.device_id or "")
            if override.error_code in forced
        ]
        task_updates: dict[str, object] = {}
        if applied:
            first_override = applied[0]
            task_updates = {
                "forced": True,
                "force_reason": first_override.reason,
                "forced_by": first_override.operator,
            }
        return self._transition(
            task,
            to_state=TaskFsmState.DEVICE_LOCK_ACQUIRE,
            message=(
                "预检通过"
                + (
                    "（软阻断已覆盖："
                    + "、".join(item.error_code.value for item in report.overridden)
                    + "）"
                    if report.overridden
                    else ""
                )
            ),
            task_updates=task_updates or None,
        )

    # ==================================================================
    # 内部：设备锁
    # ==================================================================
    def _lock_root(self) -> str:
        """设备锁根目录（§16.1）—— **唯一来源是 ``settings.lock.root``**。

        读侧（``PreflightEngine._check_device_lock``、``RecoveryRunner``）都取同样的配置。
        写侧若写死 ``DEVICE_LOCK_ROOT`` 常量，场景"目标机 ``/run`` 分区太小，
        把锁挪到 ``/tmp``"（见 ``config/settings.yaml`` 的配置说明）就会变成
        读写**各写/各读一个目录** —— 预检说"没锁"、执行期却在自己写的目录里
        拿到陈旧锁。

        本方法只负责"锁根从哪来"；目录形状由 :func:`~firmware_manager.paths.remote_device_lock_path`
        统一拼装（Layout.remote_lock_dir 也走它），三处读写的锁路径因此逐字相同。
        """
        return self._settings.lock.root.rstrip("/")

    def _lock_dir(self) -> str:
        """本 Task 的设备锁目录 —— 拼装委托给全仓唯一实现（见 paths.remote_device_lock_path）。"""
        from ...paths import remote_device_lock_path

        device_id = (self._live_device or self._device).device_id or ""
        return remote_device_lock_path(self._lock_root(), self._host.id, device_id)

    def _lock_path(self) -> str:
        """本次持锁的锁目录 —— **取锁时固化的那条路径**，未取过锁时现算兜底。

        为什么必须固化：``_lock_dir()`` 的 ``device_id`` 取自
        ``self._live_device or self._device``，而发现阶段会把 ``_live_device`` 换成
        "带 serial 的 device_id"。释放/续租时现算就会指向另一条路径 —— 真锁被
        Leak 在目标机上，症状是"自己的残锁挡住自己"。
        """
        return self._lock_dir_path or self._lock_dir()

    def _lock_meta_text(self) -> str:
        import json
        import socket
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        return json.dumps(
            {
                "controller_host": socket.gethostname(),
                "pid": __import__("os").getpid(),
                "job_id": self._job.job_id,
                "task_id": self._current_task_id,
                # 续租只刷新 heartbeat_at；acquired_at 必须是第一次取锁的时刻。
                "acquired_at": self._lock_acquired_at or now,
                "heartbeat_at": now,
                # 本次持锁的唯一标识：抢占后回读核对"锁到底落到谁手里"，续租也用它
                # 确认"这锁还是我的"（别人的锁一个字节都不动）。
                "nonce": self._lock_nonce,
            },
            ensure_ascii=False,
        )

    def _lock_dir_meta_path(self, lock_dir: str) -> str:
        """锁元数据绝对路径 —— 从 ``lock_dir`` 派生，**唯一来源**。

        以前调用点各自写 ``f"{lock_dir}/owner.meta"``（与 ``constants`` 里的
        ``DEVICE_LOCK_META_NAME`` 各写一份），改锁目录形状时容易漏改一处，
        于是"读得到锁、读不到 meta"。集中在这里，读写两侧必然同址。
        """
        from ...constants import DEVICE_LOCK_META_NAME

        return f"{lock_dir}/{DEVICE_LOCK_META_NAME}"

    def _read_lock_meta(self) -> dict[str, str]:
        """读回 ``owner.meta`` —— **先解析、后脱敏**，绝不让脱敏破坏数据。

        这里不能走 :class:`RemoteExecutor` 的返回值：``RemoteExecutor.run`` 是脱敏
        唯一出口，而脱敏正则会改写 JSON 内容（主机名 ``GERRY-PC`` 曾撞上 storcli
        凭据规则 —— 见 :func:`~firmware_manager.logstore.redact.redact` 的说明），
        于是 :func:`_parse_meta` 永远解析失败、锁永远判"无主"。
        改为取原始 stdout 解析出结构化字段后再逐个脱敏：引用路径（日志/事件/阻断
        文案）仍然零明文，锁的**归属判定**不再受脱敏影响。
        """
        if self._executor is None:
            return {}
        import shlex

        from ..preflight.checks import _parse_meta

        meta_path = self._lock_dir_meta_path(self._lock_path())
        result = self._executor.run(f"cat {shlex.quote(meta_path)} 2>/dev/null")
        raw_stdout = result.raw_stdout if result.raw_stdout is not None else result.stdout
        if result.return_code != 0 or not raw_stdout.strip():
            return {}
        parsed = _parse_meta(raw_stdout)
        return {key: redact(value) for key, value in parsed.items()}

    def _lock_dir_age_seconds(self, lock_dir: str) -> int | None:
        """目标机侧锁目录的年龄（秒）；探测不出返回 ``None``。

        **年龄一律用目标机本地时间算**（``date`` 与 ``stat`` 取自同一台机），避免主控与
        目标机时钟偏差把判龄算错（§23）。探测失败（无 ``stat``、无权限、目录已消失、
        输出不可解析）一律返回 ``None`` —— 调用方**一律保守判否**（不回收），
        把不确定性交给下一轮或人工，而不是误抢活锁。

        ``None`` 与负数是两回事，必须分开：

        * ``None`` = 探不到（目录没了 / 没有 stat）→ 不回收；
        * **负数** = 探到了，但目标机 ``date`` 比目录 mtime **早** → 目标机时钟被回拨，
          这是"锁不会自愈"的现场线索，:meth:`_acquire_device_lock` 会把它写进阻断文案。

        实现只有这一份：早先 TTL 判定与孤儿判定各拼了一份一模一样的 bash 脚本，
        改一处漏一处就会出现"陈旧锁有时抢得动、有时抢不动"。
        """
        if self._executor is None:
            return None
        import shlex

        probe = (
            f"m=$(stat -c %Y {shlex.quote(lock_dir)} 2>/dev/null); "
            'if [ -z "$m" ]; then echo -1; else echo $(( $(date +%s) - m )); fi'
        )
        result = self._executor.run(f"{self._executor_prefix()}bash -c {shlex.quote(probe)}")
        if not result.ok:
            return None
        lines = [line for line in (result.stdout or "").strip().splitlines() if line.strip()]
        if not lines:
            return None
        try:
            return int(lines[-1].strip())
        except ValueError:
            return None

    @staticmethod
    def _age_reaches(age: int | None, seconds: int) -> bool:
        """年龄是否**达到**阈值；``age is None`` 或负年龄一律 ``False``（保守：不回收）。"""
        if age is None or age < 0:
            return False
        return age >= max(int(seconds), 1)

    def _orphan_lock_is_reclaimable(self, lock_dir: str) -> bool:
        """孤儿锁（有目录、无 meta）是否可回收 —— **要求目录年龄超过一个心跳周期**。

        真正的持锁方在取锁后一个心跳内必然已更新 ``heartbeat_at``（``owner.meta``
        与被抢的叶子目录由同一次取锁动作产生），所以"目录存在超过一个心跳而 meta
        始终读不出"只可能是孤儿；而"别人刚 mkdir、正在写 meta"这段毫秒级空档
        一定远小于一个心跳周期，不会被误抢。
        """
        return self._age_reaches(
            self._lock_dir_age_seconds(lock_dir),
            max(int(self._settings.lock.heartbeat_interval), 1),
        )

    def _lock_is_stale(self, meta: dict[str, str]) -> bool:
        from ..preflight.checks import _lock_is_stale

        return _lock_is_stale(meta, ttl=self._settings.lock.ttl)

    def _steal_lock(self, lock_dir: str, meta_path: str) -> bool:
        """抢占陈旧锁：**先原子搬走旧锁，再用固定名 ``mkdir`` 作唯一仲裁，最后回读 nonce**。

        旧实现是 ``rm -rf {lock_dir}; mkdir {lock_dir}``。它错在两处：

        1. ``rm -rf`` **先删**再 ``mkdir``：两个主控同时判"陈旧"，A 删完建好，B 接着把
           A 刚建的锁删掉再建一个 —— 两边都拿到了"锁"，同时刷同一张卡（砖卡）。
        2. 只凭 marker 认领，不回读 meta：即使叶子 ``mkdir`` 的赢家不是自己，也可能
           因为时序误判。

        现在的协议把"搬走旧锁"（``mv`` 到唯一 tombstone，rename 原子）与"建新锁"
        （固定名 ``mkdir``，唯一仲裁点）分开：任何一次成功持锁，最终都必须落在同一条
        固定路径的一次成功 ``mkdir`` 上 —— 因此**双持有不可能**。``mv`` 失败说明锁
        已被别人搬走/不存在，直接让位（``__FW_STEAL_BUSY__``）。``mkdir`` 输给别人的
        抢占用 ``__FW_STEAL_LOST__``：此时旧锁已陈旧、赢家已持锁，把 tombstone 删掉即可。
        """
        if self._executor is None:  # pragma: no cover - 调用前已建立
            return False
        import shlex

        parent_dir = lock_dir.rsplit("/", 1)[0] or "/"
        # tombstone 用 nonce 命名：同一次 Task 的抢占不会与其它抢占者撞名。
        tombstone = f"{lock_dir}.stale.{self._lock_nonce}"
        marker = self._lock_marker()
        take = (
            f"mkdir -p {shlex.quote(parent_dir)} 2>/dev/null; "
            f"if mv {shlex.quote(lock_dir)} {shlex.quote(tombstone)} 2>/dev/null; then "
            f"if mkdir {shlex.quote(lock_dir)} 2>/dev/null; then "
            f"if printf '%s\\n' {shlex.quote(self._lock_meta_text())} > {shlex.quote(meta_path)} 2>/dev/null; "
            f"then echo {marker}; rm -rf {shlex.quote(tombstone)} 2>/dev/null; "
            f"else rmdir {shlex.quote(lock_dir)} 2>/dev/null; echo __FW_LOCK_WRITE_FAILED__; fi; "
            f"else rm -rf {shlex.quote(tombstone)} 2>/dev/null; echo __FW_STEAL_LOST__; fi; "
            f"else echo __FW_STEAL_BUSY__; fi"
        )
        result = self._executor.run(f"{self._executor_prefix()}bash -c {shlex.quote(take)}")
        if not (result.ok and marker in (result.stdout or "")):
            return False
        # 回读 nonce：确认锁最终落在我们手里（而不是被另一个抢占者覆盖）。
        return self._verify_lock_ownership()

    def _lock_dir_is_old(self, lock_dir: str) -> bool:
        """目标机侧锁目录 mtime 距今超过 ``lock.ttl`` 即判 ``True``（孤儿锁兜底回收）。

        判据与探测实现全部委托给 :meth:`_lock_dir_age_seconds` /
        :meth:`_age_reaches`：**同一个事实只能有一个实现**，否则"改了一处漏了另一处"
        会让陈旧锁时而抢得动、时而抢不动（§23 时钟偏差与判龄口径）。
        """
        return self._age_reaches(
            self._lock_dir_age_seconds(lock_dir), max(int(self._settings.lock.ttl), 1)
        )

    def _lock_marker(self) -> str:
        return f"__FW_LOCK_{self._task_key()}__"

    def _task_key(self) -> str:
        return f"{self._job.job_id}:{self._current_task_id}"

    # ==================================================================
    # 远端命令观察点（"这台机器上执行了什么、回了什么"）
    # ==================================================================
    def _note_remote(self, record) -> None:
        """接住一条远端命令记录并转交观察点（Adapter / DiscoveryEngine 都走这里）。

        **两处归属都在这里补齐** —— 观察点必须装在**本类**而不是 Adapter 上：

        * ``stage`` 取当前步骤（见 :attr:`_stage`）。记录产生在传输层，它不知道自己在
          "扫描设备"还是"传送固件"；Adapter 虽是按方法调的，但它的 ``_exec`` 会在同一
          步骤内被复用于探工具、读版本等多个用途 —— 以 Runner 的步骤归属为准，
          界面上的步骤名才与用户看到的流程一致。
        * ``host_id`` / ``device_id`` 取**实测设备**（发现之后）而不是计划期快照：
          一台机器的 device_id 可能因重新发现而变化，展示层按它归类不能张冠李戴。

        **落盘在改派观察点之前，且不以 ``state`` 是否存在为前提**：生产链路的
        ``state`` 一定在（``JobOrchestrator`` 从 ``ctx.state()`` 取），但把
        "设备级日志"挂在状态管理器上会让单测/恢复重放里那份日志凭空消失 ——
        而日志正是这些场景下唯一的取证来源。回放给界面的那份由
        :func:`quiet_display_record` 掐掉整段旁证输出（``show termlog``），落盘一字不少。
        """
        device = self._live_device or self._device
        record = replace(
            record,
            stage=self._stage.value,
            host_id=getattr(device, "host_id", "") or self._host.id,
            device_id=getattr(device, "device_id", "") or self._device.device_id,
            task_id=self._current_task_id,
        )
        self._write_remote_log(record)
        if self._state is None:
            return
        if (recorder := getattr(self._state, "remote_recorder", None)) is not None:
            recorder(quiet_display_record(record, layout=self._layout, job_id=self._job.job_id))

    def _write_remote_log(self, record) -> None:
        """把一条远端命令记录落进设备级 ``*.log``（§19.1，**按 host_id/device_id 归类**）。

        两个出口各写一份，是刻意的分工：

        * ``logs/<job>/<host_id>/host.log`` —— **按目标机归类**（即"按 IP 归类"的落盘面，
          ``host_id`` 与 IP 在清单里一一对应）。现场把一台机器的日志整段发给厂商时，
          不必在设备目录树里挨个文件拼。
        * ``logs/<job>/<host_id>/<device_id>/<stage>.log`` —— 按设备与阶段细分的取证件
          （``preflight.log`` / ``upload.log`` / ``upgrade.log`` …）。

        写失败一律忽略：这是审计产物，磁盘满或目录权限错**不得**让正在进行的刷写失败
        （与 :meth:`~firmware_manager.core.orchestrator.JobOrchestrator._append_job_log`
        同一取舍）。
        """
        manager = self._log_manager
        if manager is None or not record.host_id or not record.device_id:
            return
        from datetime import datetime, timezone

        entry = LogRecord(
            timestamp=datetime.now(timezone.utc),
            job_id=self._job.job_id,
            task_id=record.task_id or None,
            host_id=record.host_id,
            device_id=record.device_id,
            stage=self._stage,
            command=record.command or None,
            return_code=record.return_code,
            stdout=record.output,
            error_code=None,
            result=record.error or None,
        )
        stage = self._stage
        with contextlib.suppress(Exception):  # 审计产物失败不得反噬执行（见 docstring）
            manager.write_host(entry)
        with contextlib.suppress(Exception):
            manager.write_device(entry, stage)

    def _executor_prefix(self) -> str:
        """提权前缀（与 Adapter 共用同一来源，禁止各自硬编码）。"""
        if self._ssh is None:
            return ""
        try:
            prefix = self._ssh.privilege_prefix()
        except Exception:
            return ""
        return f"{prefix} " if prefix else ""

    # ==================================================================
    # 内部：重启与设备存在性
    # ==================================================================
    def _power_cycle_required(self) -> bool:
        """本机是否必须**断电冷启动**才激活固件（计划期盖章，见 ``reboot_policy``）。

        读的是**计划条目**而不是固件 Manifest：执行期重启口径只允许一个来源，Manifest
        只在计划期参与评定（``tests/test_reboot_flag_single_source.py`` 钉的就是这条）。
        """
        return bool(getattr(self._entry, "power_cycle_after_upgrade", False))

    def _ac_power_cycle_required(self) -> bool:
        """本机是否必须**AC 完全掉电**（现场拔电）才激活固件（计划期盖章，2026-10-23）。

        与 :meth:`_power_cycle_required` 同一来源（计划条目）、同一层，但执行语义相反：
        True 时 **平台不下发任何重启/冷启动命令**，只提示现场拔电，并等主机离线→回环。
        """
        return bool(getattr(self._entry, "ac_power_cycle_after_upgrade", False))

    def _issue_reboot(self) -> bool:
        """主机内下发重启：默认 ``shutdown -r now``，本机需要冷启动时改用 ipmitool。

        失败原因写进 ``self._reboot_dispatch_error``（错误码 + 人话），由
        :meth:``_enter_host_reboot`` 落成终态 —— "这台机器没装 ipmitool"与
        "主机已失联"必须给出不同的错误码，否则现场只看到一句猜不到原因的"重启失败"。
        """
        self._reboot_dispatch_error = None
        #: 下发成功但**未收到确认**时的现场说明（只读回读结论），非空时进结算文案。
        self._reboot_dispatch_note = ""
        if self._executor is None:
            return False
        if self._ac_power_cycle_required():
            # AC 完全掉电：平台**不下发任何命令**（连 chassis power cycle 都不发）。
            # 返回 True = "激活动作已移交给现场"，不是"命令已下发" —— 由
            # _wait_until_reachable(require_down=True) 观测离线→回环来定论。
            self._reboot_dispatch_note = (
                "本机固件要求 AC 完全掉电：平台按下达口径**不下发任何重启/冷启动命令**，"
                "请立即拔掉/切断主机全部 AC 输入，彻底断电后再上电"
            )
            return True
        if self._power_cycle_required():
            return self._issue_power_cycle()
        import shlex

        # 与 flash 同源：走 run_detached（读到哨兵就收手）而不是 run（等 stdout EOF）。
        # ``shutdown`` 在部分发行版上会一直挂着不返回，等 EOF 就是把 60s 超时耗满 ——
        # 那段时间里重启等待根本没开始。
        command = f"{self._executor_prefix()}bash -c {shlex.quote('nohup shutdown -r now >/dev/null 2>&1 & sleep 1; echo submitted')}"
        result = self._executor.run_detached(command, timeout=60)
        # reboot 会切断会话：命令返回码不可期待，只要提交动作本身送达即算成功。
        return bool(result.ok or result.timed_out or result.error_code is None)

    def _issue_power_cycle(self) -> bool:
        """断电冷启动：**主控带外**为主（默认 pyghmi），被控机 KCS 兜底。

        用户口径（2026-10-14）：现场被控机**不保证装了 ipmitool**，所以把下发点移到
        **主控机** —— 主控用 BMC 地址 + 账号口令走带外 chassis power cycle；带外不可用
        （没配 BMC / BMC 不可达 / 主控既没有 pyghmi 也没有 ipmitool）时才回退到被控机
        本地 KCS（ipmitool chassis power cycle，走 /dev/ipmi0，不需要 BMC 口令）。
        2026-10-16：主控侧默认传输换成纯 Python 的 pyghmi（现场主控是 Windows，没有
        ipmitool 官方构建），ipmitool 退为兜底 —— 两条传输发的是同一条 IPMI 命令。

        两条通道都失败时，错误信息必须**同时**给出两边的原因：只报"重启失败"会让现场
        在"被控机没工具"和"BMC 连不上"之间来回猜（与 2026-10-13 的坑同一类）。
        """
        if self._executor is None:
            return False
        self._reboot_dispatch_error = None
        self._reboot_dispatch_note = ""
        oob = self._try_oob_power_cycle()
        if oob.ok:
            return True
        if not oob.resend_safe:
            # 写请求**已经上路**、只是没收到确认（回包丢失 / 掉电掐断了会话）。
            # 此时绝不能再用 KCS 补一条：那可能把一次已生效的冷启动做成**两次掉电**
            # （设备连掉两次电），正是 2026-10-19 方案 B 要堵的口子。
            # 口径：当作"已下发"，交给 WAIT_REBOOT 的三通道探测判定真实结果 ——
            # 真掉了会被观测到；没掉则最终由 REBOOT_TIMEOUT / 版本校验收口。
            self._reboot_dispatch_note = oob.reason
            return True
        return self._issue_power_cycle_via_kcs(oob.reason)

    def _try_oob_power_cycle(self) -> OobPowerResult:
        """主控带外下发（含**有界重试**与发送后**真相确认**，2026-10-19 B 项）。

        账号/口令由 Host.bmc_login() 解析（凭据解析的唯一归属）。

        重试语义（有界，与"禁止无限自动重试"不冲突）：

        * resend_safe=True（连会话都没建起来 / 请求确定没生效）→ 重发不可能造成
          第二次冷启动，安全重试到 OOB_POWER_CYCLE_ATTEMPTS 次。这正对
          2026-10-19 现场：BMC 偶发慢响应让建链超时，一次失败就整台机器判死。
        * resend_safe=False 且 ok=False（请求可能已生效、回包没回来）→ **绝不重发**
          （那可能是第二次掉电）。改做只读 probe_power_state 真相确认，结论只写进
          reason 供现场判断；是否算"已下发"由 _issue_power_cycle 决定。

        重试策略归 Core（PRD R47），本方法只调用 oob_power 的单次原语。
        """
        from ..oob_power import OobPowerResult, issue_power_cycle, probe_power_state

        host = getattr(self, "_host", None)
        username: str | None = None
        password: str | None = None
        login = getattr(host, "bmc_login", None)
        if callable(login):
            username, password = login()
        bmc_address = getattr(host, "bmc_address", None)

        result = issue_power_cycle(bmc_address=bmc_address, username=username, password=password)
        attempts = 1
        while not result.ok and result.resend_safe and attempts < OOB_POWER_CYCLE_ATTEMPTS:
            attempts += 1
            result = issue_power_cycle(
                bmc_address=bmc_address, username=username, password=password
            )
        if result.ok or result.resend_safe:
            return result

        # 写请求已上路、确认缺失：只读回读判断"到底掉没掉电"，绝不盲重发。
        confirmation = probe_power_state(
            bmc_address=bmc_address, username=username, password=password
        )
        evidence = (
            f"只读回读电源态={confirmation.power_state or '未知'}"
            if confirmation.ok
            else f"只读回读也不通（{confirmation.reason}）"
        )
        return OobPowerResult(
            attempted=result.attempted,
            ok=result.ok,
            resend_safe=result.resend_safe,
            power_state=confirmation.power_state,
            reason=f"{result.reason}；{evidence}（共下发 {attempts} 次，未再重发）",
        )

    def _issue_power_cycle_via_kcs(self, oob_reason: str) -> bool:
        """兜底通道：被控机本地 KCS（2026-10-13 B-1 口径，保留）。

        先探一次工具：chassis power cycle 下发后机器立刻掉电、SSH 会话随之断掉，
        "命令没找到"与"命令生效了、机器正在掉电"在返回值上分不开 —— 不先探一次就必然
        把"没装工具"记成"重启失败/主机失联"。没有工具就**如实报错**（TOOL_MISSING），
        绝不当成"已经下发过"。oob_reason 只用于失败时把带外那一路的原因一并报出去。
        """
        from ...core.activation import HOST_IPMITOOL_PROBE, HOST_POWER_CYCLE_COMMAND

        probe = self._executor.run(f"{self._executor_prefix()}{HOST_IPMITOOL_PROBE}", timeout=30)
        if not probe.ok:
            self._reboot_dispatch_error = (
                ErrorCode.TOOL_MISSING,
                "断电冷启动指令**没有下发**（注意：不是主机失联，机器仍在带电运行）："
                f"主控带外通道不可用（{oob_reason}），被控机上也没有 ipmitool。"
                "固件**已写入设备但未激活**：请先修好带外通道（BMC 连通性 / 凭据 / 主控 "
                "pyghmi），或给被控机装上 ipmitool，再重新下发冷启动；"
                "也可以现场手动断电冷启动（关机、等 10 秒再上电）。"
                "事后请用 fwmanager scan 重读设备版本，核对是否达到目标版本。",
            )
            return False
        import shlex

        quoted = shlex.quote(
            f"nohup {HOST_POWER_CYCLE_COMMAND} >/dev/null 2>&1 & sleep 1; echo submitted"
        )
        result = self._executor.run_detached(
            f"{self._executor_prefix()}bash -c {quoted}", timeout=60
        )
        # 与 shutdown 同源：断电会掐断会话，命令返回码不可期待，送达即算成功。
        return bool(result.ok or result.timed_out or result.error_code is None)

    def _read_boot_id(self) -> str | None:
        """只读回读目标机的 boot_id（重启证据的基线与复核）；拿不到一律返回 None。

        为什么需要它：AC 完全掉电的「必须先观测到离线」靠 30s 采样的**瞬时快照**，
        抓不住短时掉电 —— 2026-10-23 现场（JOB-20261023T085856）3-5s 拔电上电，
        900s 内约 30 次采样全部落在在线窗口，于是误判「现场没有执行 AC 拔电」。
        boot_id 是**持久**证据：只要机器真的重新开过机，它在任意一次后续采样里都会
        与基线不同，与采样频率无关。

        记得住这条，就明白**为什么这里不复用执行期那条长连接（self._executor）**：
        这条探测恰恰要在「机器刚重启过」的窗口里跑，而那时长连接已随机器一起断了，
        且 SSHManager.client() 不会重连 —— 复用它会每 30s 稳定失败，证据永远是
        「没变化」，修复就此落空。故与 cleanup_remote_work_dirs 同一口径：自开一条
        短会话、读完即关。只在下行门判「主机可达」时才调用，代价是一次正常建连。

        拿不到（建不起来 / 命令失败 / 老内核无此文件 / 输出为空）返回 None：调用方
        必须当作「没有证据」，退回原有口径，绝不能因此判成功。
        """
        from ...transport.executor import RemoteExecutor
        from ...transport.ssh import SSHManager

        ssh = None
        try:
            ssh = SSHManager(self._host, self._settings)
            if not ssh.connect().is_success:
                return None
            executor = RemoteExecutor(ssh, self._settings)
            result = executor.run(_BOOT_ID_PROBE, timeout=30)
            if getattr(result, "error_code", None) is not None or getattr(
                result, "timed_out", False
            ):
                return None
            for token in str(getattr(result, "stdout", "") or "").split():
                if token.startswith("BOOT_ID="):
                    value = token.split("=", 1)[1].strip()
                    return value or None
            return None
        except Exception:
            return None
        finally:
            if ssh is not None:
                with contextlib.suppress(Exception):  # 关会话失败不掩盖探测结论
                    ssh.close()

    def _ac_power_off_timeout(self) -> int:
        """**等现场执行 AC 拔电**的预算（秒）—— 与回环预算 ``reboot_timeout`` 分开。

        只用于"人工拔电"这一段（``_wait_until_reachable(require_down=True)`` 的下行门）：
        现场走到机柜、切断全部 AC 输入需要时间，默认 60 分钟（2026-10-27 用户口径）；
        一旦观测到离线，回环上电仍按 ``reboot_timeout``（默认 15 分钟）**重新起算满额**。
        """
        return max(0, int(self._settings.timeout.ac_power_off_timeout))

    def _down_gate_budget(self, *, require_down: bool) -> int:
        """下行门（先确认主机掉下去）的预算。

        * 人工 AC 拔电：整个 ``ac_power_off_timeout``（默认 60 分钟）—— 拔电时刻由现场决定；
        * 自动重启 / 冷启动：``reboot_timeout`` 的 1/6，夹在 [30, 120] 秒内（见
          :meth:`_wait_until_reachable` 的注释）。
        """
        if require_down:
            return self._ac_power_off_timeout()
        reboot_budget = max(0, int(self._settings.timeout.reboot_timeout))
        return min(max(reboot_budget // 6, 30), 120)

    def _wait_until_reachable(
        self,
        *,
        require_down: bool = False,
        on_down_observed: Callable[[], None] | None = None,
    ) -> bool:
        """**先确认主机确实掉下去，再等它回到系统**；超时返回 ``False``（→ ``REBOOT_TIMEOUT``）。

        两个阶段（现场踩过，缺一不可）：

        1. **下行门**：``shutdown -r now`` 是**异步**的 —— 命令返回后 SSH 在若干秒内
           仍然可用（内核还在关服务、卸载文件系统）。不做这一步，紧接着的第一次探测
           会立刻判"已回环"，于是工具在机器真正断电的那一刻去重连 → 必然失败。
           现场表现就是"固件已经刷上去了，状态却报主机不可达"。
        2. **上行等待**：按 ``reboot_timeout`` 的**剩余预算**轮询回环（总预算从下发
           重启那一刻起算，不会因为多了一个下行门就把等待时间翻倍）。
        3. **人工 AC 掉电（``require_down=True``）**：本机固件声明 AC 完全掉电时，平台不下发
           命令，拔电时刻由现场决定 —— 此时下行门预算取 **``ac_power_off_timeout``**
           （默认 3600s = 60 分钟；2026-10-27 用户口径），且**必须观测到离线**才继续等回环；
           预算内一直在线 → 返回 ``False``。否则机器在工位上一直通着电，上行等待会立刻
           看到"可达"并把它当成已回环。
           一旦观测到离线（= 现场刚拔完电），**上行预算重新起算满额** ``reboot_timeout``
           （默认 900s）—— 现场走过去拔电的时间不该吃掉等开机的时间；**拔电后这段逻辑
           与改动前完全一致**。
           故 AC 路径最坏总时长约为 ``ac_power_off_timeout + reboot_timeout``
           （默认 60 分钟 + 15 分钟 = 75 分钟）。
        4. **状态换挡（``on_down_observed``）**：观测到离线的那一刻**回调一次**，让上层把任务
           从 ``REBOOTING``（等现场拔电）推进到 ``WAIT_REBOOT``（等系统回环）。界面据此把
           "等拔电"与"等启动"分成两段分别计时 —— 2026-10-24 现场（JOB-20261024T010313）
           两段共用一个状态时，现场拔完电只看到一个不断增长的秒表，无从知道工具是否已经
           看见掉电、该不该上电。**没观测到离线就不回调**：上层靠它换挡，没换挡就不能
           宣称"已断电"。

        返回值是**布尔**而非探测结果对象：:class:`LivenessProbeResult` 是 dataclass，
        ``if result:`` 恒为真，会让"重启超时"永远检测不到 —— 调用方必须看
        ``result.reachable``，本方法已经把这一步做掉。

        ⚠️ 关键字是 ``timeout_seconds``（不是 ``timeout``）。曾经这里写成
        ``timeout=``，于是**每一次**重启都抛 ``TypeError``：重启等待从未真正跑过，
        设备永久停在 ``WAIT_REBOOT``，界面上表现为"机器早就重启进系统了，
        状态还卡在等待重启/重启中"。
        """
        from ...transport.liveness import LivenessProber

        prober = LivenessProber(self._settings)
        reboot_budget = max(0, int(self._settings.timeout.reboot_timeout))
        interval = max(5, int(self._settings.timeout.device_lost_rescan_interval))
        started = time.monotonic()

        # ① 下行门：
        #    * 自动重启 / 冷启动：预算取 reboot_timeout 的 1/6，夹在 [30, 120] 秒内 ——
        #      太短会误判"没掉线"（重启指令还没生效就放弃），太长会把上行预算吃光。
        #    * **人工 AC 掉电**：拔电时刻由现场决定，整个 ``ac_power_off_timeout``
        #      （默认 60 分钟）都用来等"观测到离线"；观测不到就**不能**判成功（机器一直通着电，
        #      上行等待会立刻看到"可达"）。
        #    AC 路径的下行门与上行门是**两条独立预算**（观测到离线后上行重新起算满额
        #    ``reboot_timeout``，默认 15 分钟）。
        down_budget = self._down_gate_budget(require_down=require_down)
        down_deadline = started + down_budget
        #: 重启证据基线（只有人工 AC 会取；拿不到就是 None，退回"必须看到掉线"的旧口径）。
        baseline = getattr(self, "_reboot_baseline_boot_id", None)
        last = prober.probe(self._host)
        went_down = not last.reachable
        evidence = _DOWN_EVIDENCE_OFFLINE if went_down else ""
        while not went_down and time.monotonic() < down_deadline:
            time.sleep(min(interval, max(0.0, down_deadline - time.monotonic())))
            last = prober.probe(self._host)
            if not last.reachable:
                went_down, evidence = True, _DOWN_EVIDENCE_OFFLINE
                continue
            # 短时掉电的补盲（C：或判据）：存活采样看不到的，靠 boot_id 变化定论。
            if require_down and baseline:
                current = self._read_boot_id()
                if current is not None and current != baseline:
                    went_down, evidence = True, _DOWN_EVIDENCE_BOOT_ID

        #: 让上层区分"没等到拔电"与"拔了电但没起来"（两种收口话术不同）。
        self._last_wait_went_down = went_down
        #: 判定依据（offline / boot_id），进等待说明与超时归因。
        self._last_wait_down_evidence = evidence

        if require_down and not went_down:
            from ...estimates import format_duration

            self._last_probe_result = last
            #: boot_id 核过且没变，才算"两条证据都拿不到"；没取到基线就不能这么说。
            boot_hint = (
                "（已回读 boot_id：与基线一致，机器确实没有重新启动）"
                if baseline
                else "（未能取到 boot_id 基线，本次仅凭存活采样判定）"
            )
            self._last_reboot_note = (
                f"等待 {format_duration(time.monotonic() - started)} 未观测到主机离线："
                "现场可能没有执行 AC 完全掉电（拔电）" + boot_hint
            )
            return False

        # 状态换挡交给上层：AC 路径用它把「等拔电」与「等回环」分成两个状态（界面据此分段
        # 计时）。放在这里 = 只在**真的观测到离线**、且已排除"压根没拔电"之后才回调。
        if went_down and on_down_observed is not None:
            on_down_observed()

        # 现场拔电是**人工动作**，不该吃掉本 Task 自己的预算（``_deadline`` 只约束工具侧
        # 的稳定期与版本重读重试）。不把这段时间补回去，默认 60 分钟的预算一用完，刷后
        # 稳定期与验证重试都会被判"已超时"而跳过 —— 那不是"拔电后逻辑不变"。
        if require_down and self._deadline is not None:
            self._deadline += time.monotonic() - started

        # ② 上行等待：
        #    * 自动重启 / 冷启动：用**剩余**预算（已用掉的下行等待从总预算里扣掉）——
        #      总预算从下发重启那一刻起算，不会因为多了一个下行门就把等待时间翻倍。
        #    * **人工 AC 掉电**：观测到离线 = 现场刚拔完电，回环预算**重新起算满额**
        #      ``reboot_timeout``（2026-10-23 用户口径）—— 走过去拔电的时间不该吃掉等开机的时间。
        if require_down:
            remaining = float(reboot_budget)
        else:
            remaining = max(0.0, reboot_budget - (time.monotonic() - started))
        result = prober.wait_until_reachable(host=self._host, timeout_seconds=int(remaining))
        #: 最后一次探测结果留给上层写失败原因（带外证据决定"继续等"还是"现场介入"）
        self._last_probe_result = result
        #: 等待过程的证据（进事件流/日志）：判"机器回来了"到底凭什么。
        self._last_reboot_note = self._describe_reboot_wait(
            went_down=went_down,
            result=result,
            elapsed=time.monotonic() - started,
            evidence=evidence,
        )
        return result.reachable

    def _down_evidence_text(self) -> str:
        """下行门放行的依据（人话）—— 换挡文案与超时归因共用一处措辞。

        ``boot_id`` 那条要写清楚：短时掉电（2026-10-24 实测窗口只有 27 秒）可能整个
        落在两次采样之间，采样里根本看不到离线 —— 但重启一定换 boot_id。
        """
        if getattr(self, "_last_wait_down_evidence", "") == _DOWN_EVIDENCE_BOOT_ID:
            return "boot_id 与基线不同（机器确实重新启动过，短时掉电也算）"
        return "已观测到主机离线"

    @staticmethod
    def _describe_reboot_wait(
        *, went_down: bool, result: object, elapsed: float, evidence: str = ""
    ) -> str:
        """把"怎么判定机器回到系统"说成一句人话（日志/事件流留痕）。

        三通道证据必须同时给出：只看 SSH 会把"网络通但 sshd 没起"判成没回来；
        只看带外（BMC）会把"机器带电"误判成已回环（§14 的经典错误）。

        evidence 说明下行门凭哪条证据放行：boot_id 变化时，机器很可能**整个重启窗口
        都落在采样间隙里**，"已观测到主机离线"是假话，不能这么写。
        """
        from ...estimates import format_duration

        state = getattr(getattr(result, "state", None), "value", "UNKNOWN")
        ssh_up = bool(getattr(result, "ssh_up", False))
        ping_up = bool(getattr(result, "ping_up", False))
        if evidence == _DOWN_EVIDENCE_BOOT_ID:
            phase = "已判定主机重新启动（boot_id 与基线不同，重启已生效）"
        elif went_down:
            phase = "已观测到主机离线（重启已生效）"
        else:
            phase = "未观测到主机离线（可能重启很快，或重启指令未生效）"
        return (
            f"{phase}；等待 {format_duration(elapsed)} 后判定 {state}"
            f"（SSH={'可用' if ssh_up else '不可用'}、"
            f"带内 Ping={'通' if ping_up else '不通'}）"
        )

    def _probe_presence(self) -> bool:
        adapter = self._adapter
        live = self._live_device or self._device
        if adapter is None:
            return True  # 无 Adapter 时不得凭空判设备丢失（宁可继续验证，由 Verify 定论）
        try:
            if adapter.probe_pci_presence(live):
                return True
            relocated = _relocated_after_flash(adapter, live)
        except Exception:
            return False
        if relocated is None:
            return False
        # 记的是"真的走过重定位"这条事实，不是拿 live/plan 的 BDF 差值去猜：非 Switch
        # 品类靠 serial 兜底重匹配时也会出现两个 BDF 不同，用差值判会把「重新枚举」
        # 事件误打到 RAID/HBA 上。
        self._relocated_from = live.pci_address
        self._live_device = relocated
        return True

    def _rescan_until_visible(self, task: UpgradeTask) -> bool:
        """超时窗内周期触发 PCI rescan 并重探测（§14 关键约束 7）。

        单次读不到设备即判 ``DEVICE_LOST`` 是不可接受的乐观失败 —— 控制器 flash 后
        短暂从总线消失属高频现象且多数可经 rescan 恢复。
        """
        if self._executor is None:
            return False
        window = self._settings.timeout.device_lost_probe_window
        interval = max(5, self._settings.timeout.device_lost_rescan_interval)
        deadline = time.monotonic() + window
        first = True
        while time.monotonic() < deadline:
            if not first:
                time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            first = False
            self._emit(task, TaskEventName.PCI_RESCAN_TRIGGERED, message="触发 PCI rescan 重探测")
            self._trigger_pci_rescan()
            if self._probe_presence():
                return True
        return False

    def _trigger_pci_rescan(self) -> None:
        if self._executor is None:  # pragma: no cover - 调用前已建立
            return
        import shlex

        self._executor.run(
            f"{self._executor_prefix()}bash -c {shlex.quote('echo 1 > /sys/bus/pci/rescan')}",
            timeout=60,
        )

    # ==================================================================
    # 内部：杂项
    # ==================================================================
    def _check_controller_index_drift(self, task: UpgradeTask, live: Device) -> str | None:
        """命令下发前重新解析 cIndex，与发现期快照比对（§8 R24）。

        不一致即 ``CONTROLLER_INDEX_DRIFT``：说明设备定位在两处解析间发生了漂移，
        继续下发命令可能打到**别的卡**上 —— 这是代价最高的一类错误。

        **不止比对 cIndex，还比对型号**（"产品型号和控制器序号对不对得上"）：
        一台机器上 c0/c1/c2 常常是不同型号的卡（现场 srv-001 就是 c0 = MegaRAID
        9560-8i、c1 = HBA 9500-8i）。只比对序号时，一旦工具输出的控制器块被切错，
        两个序号仍然自洽、看不出任何异常，而 flash 会打在另一张卡上。
        型号由 :meth:`~firmware_manager.adapters.base.DeviceAdapter.controller_binding_of`
        从**同一个块**里读出来，与序号互为证据；读不到型号时**不阻断**
        （那是"少了加强校验"，不是"发现矛盾"）。
        """
        adapter = self._adapter
        if adapter is None or not live.pci_address:
            return None
        try:
            resolved = adapter.resolve_controller_index(live.pci_address)
        except Exception as exc:
            return f"cIndex 解析异常：{exc}"
        if not resolved.is_success:
            return resolved.message
        current_index = str(resolved.payload.get("controller_index") or "")
        if not current_index:
            return "cIndex 解析结果为空（fail-closed）"
        snapshot = live.controller_index_raw
        if snapshot and current_index != snapshot:
            return (
                f"cIndex 两次解析不一致：发现期={snapshot} 下发前={current_index}"
                "（可能打到别的卡，禁止继续）"
            )
        mismatch = self._controller_model_mismatch(live, current_index)
        if mismatch is not None:
            return mismatch
        return None

    def _binding_evidence(self, live: Device) -> dict[str, str] | None:
        """``BDF → {cIndex, 型号, 序列号}`` 的绑定证据（**每个 BDF 一次任务只读一次**）。

        两个调用方（型号复核 :meth:`_controller_model_mismatch` 与留痕
        :meth:`_controller_binding_note`）问的是同一件事，而答案来自同一条只读命令
        （``storcli64 /call show all``）。不缓存就会在刷写前连发三条一模一样的命令，
        且**最后一条落在 ``UPGRADE`` 阶段里** —— 日志上就是「刷写固件 ·
        storcli64 /call show all」，正是现场被误读成"刷写命令写错了"的那一行。

        异常一律吞掉并返回 ``None``：绑定证据是**加强校验与留痕**，不是主链路的判据，
        它自己出错不该把一次刷写打断（fail-open；真正的 fail-closed 在
        :meth:`_check_controller_index_drift` 的 cIndex 复校上）。
        """
        adapter = self._adapter
        pci = live.pci_address or ""
        if adapter is None or not pci:
            return None
        if pci in self._binding_cache:
            return self._binding_cache[pci]
        try:
            binding = adapter.controller_binding_of(pci)
        except Exception:
            binding = None
        self._binding_cache[pci] = binding
        return binding

    def _controller_model_mismatch(self, live: Device, current_index: str) -> str | None:
        """刷写前的**绑定复核**：目标控制器块里读出的型号是不是这台设备那个型号。

        返回 ``None`` = 通过 / 拿不到证据（不阻断）；返回字符串 = 必须阻断的理由。

        ``current_index`` 已由 :meth:`_check_controller_index_drift` 解析并比对过，
        这里只追加"型号"这一维，两者合起来才是完整的绑定证据。
        """
        if self._adapter is None:
            return None
        binding = self._binding_evidence(live)
        if not binding:
            return None
        if str(binding.get("controller_index") or "") not in ("", current_index):
            return (
                f"控制器绑定自相矛盾：按 BDF 定位到 {current_index}，"
                f"同一份输出的块却报 {binding.get('controller_index')}（禁止继续）"
            )
        reported = str(binding.get("model") or "").strip()
        expected = str(live.model or "").strip()
        if not reported or not expected:
            return None
        if _model_text_matches(expected, reported):
            return None
        return (
            f"产品型号与控制器序号对不上：BDF {live.pci_address} 定位到 {current_index}，"
            f"但该控制器报的型号是「{reported}」，而本次要刷的设备是「{expected}」"
            "（同一台机器上多张卡时控制器序号可能已重排，禁止继续）"
        )

    def _controller_binding_note(self, live: Device) -> str:
        """把"刷的是哪张卡"的绑定证据写成一句人话（进事件与日志）。

        现场最常被问的就是"这台机器上有 c0/c1/c2，你到底刷了哪一张"。
        答案必须由**三条自洽的证据**组成：BDF（总线地址，身份锚点）+ 控制器序号
        （下发给工具的是它）+ 型号/序列号（证明序号指向的确实是那张卡）。

        证据走 :meth:`_binding_evidence`（带缓存）：它通常已在
        :meth:`_check_controller_index_drift` 的型号复核里读过，这里不再多发命令；
        而且调用点必须在 ``_stage`` 翻到 ``UPGRADE`` **之前** —— 否则万一缓存未命中，
        这一条只读的 ``show all`` 会顶着「刷写固件」的名头进日志。
        """
        if self._adapter is None or not live.pci_address:
            return ""
        binding = self._binding_evidence(live) or {}
        index = str(binding.get("controller_index") or live.controller_index_raw or "").strip()
        if not index:
            return ""
        parts = [f"目标控制器 {index} ← BDF {live.pci_address}"]
        model = str(binding.get("model") or live.model or "").strip()
        if model:
            parts.append(f"型号 {model}")
        serial = str(binding.get("serial") or live.serial or "").strip()
        if serial:
            parts.append(f"序列号 {serial}")
        return "；".join(parts)

    def _synthesize_entry(
        self, task: UpgradeTask, live: Device, manifest: FirmwareManifest
    ) -> UpgradePlanEntry:
        """非计划驱动执行时，由实时快照合成一条等价计划条目供预检消费。"""
        from ...constants import PlanAction
        from ...core.activation import needs_power_cycle

        return UpgradePlanEntry(
            host_id=self._host.id,
            device_id=live.device_id or "",
            pci_address=live.pci_address,
            serial=live.serial,
            controller_alias=live.controller_index_raw,
            controller_mode=live.controller_mode,
            current_version=live.firmware_version or "unknown",
            target_version=manifest.target_version,
            firmware_id=manifest.id,
            firmware_sha256=manifest.firmware.sha256,
            action=PlanAction.UPGRADE,
            risk_level="high" if live.boot_device_for_risk else "medium",
            # 非计划驱动执行（手上没有计划条目）时只能现取自 Manifest —— 本来
            # 就是"合成一条等价条目"，没有计划期盖的章可用（2026-10-13，B-1）。
            power_cycle_after_upgrade=needs_power_cycle(manifest.effective_activation),
            rollback_path=task.rollback_path,
            rollback_version=task.rollback_version,
            rollback_artifact=task.rollback_artifact,
            rollback_supported=task.rollback_path is not RollbackPath.NONE,
            rollback_class=task.rollback_class
            if task.rollback_path is not RollbackPath.NONE
            else "C",
        )

    #: 当前 Task 标识（供锁 meta 与远端工作目录拼接；**绝不参与设备身份**，§8 R1）。


# ======================================================================
# 模块级工具
# ======================================================================
def _model_text_matches(left: str, right: str) -> bool:
    """型号"归一化包含"比对（与产品表 ``ProductModel.matches`` 同口径）。

    为什么要包含而不是相等：同一张卡在不同来源里写法不同
    （``LSI MegaRAID 9560-16i`` / ``MegaRAID 9560-16i`` / ``9560-16i``），
    归一化后去分隔符再互相比包含，才不会把同一张卡判成两张。
    """
    import re

    def norm(value: str) -> str:
        return re.sub(r"[\s\-_./]", "", str(value or "").strip().lower())

    a, b = norm(left), norm(right)
    if not a or not b:
        return False
    return a in b or b in a


#: lspci 只读兜底伪 Adapter 的名字（见 ``DiscoveryEngine._lspci_devices``）。
#: 它不是真 Adapter：拿它去收窄发现会把"靠 lspci 兜底找设备"这条退路一起挡掉。
_PCI_FALLBACK_ADAPTER: Final[str] = "PciFallback"


def _adapter_unavailable_reason(name: str) -> str:
    """``Adapter X 不可用或未注册``的**可执行**说法。

    ``PciFallback`` 不是 Adapter 的能力缺失，而是"这张卡只有 lspci 级别的只读发现"
    —— 正常计划不会把它排进 UPGRADE（见 ``planner._has_flashing_adapter``）。
    这里出现它，说明手上拿的是**旧版本生成的计划**（那时按 ``device.adapter`` 是否
    为空判，兜底条目被误排进计划）。把修法直接写进错误文案，免得现场拿着一个
    看不出下一步的 TOOL_MISSING 干耗。
    """
    if name == "PciFallback":
        return (
            "这张卡只有 lspci 只读发现（未读到固件版本，也没有可用的厂商 Adapter），"
            "不能刷写。请重新执行「② 生成计划」——新版本会把它如实判为 UNSUPPORTED；"
            "若该卡本应可刷，先确认机型对应的 Adapter 是否已实现（当前未实现的有："
            "Linkdata HBA 2230 系列、PCIe Switch）。"
        )
    return f"Adapter {name} 不可用或未注册"


def _match_card_member(member, live_devices: list[Device]) -> Device | None:
    """在本次发现结果里定位同卡成员（BDF → ``device_id`` → ``serial``）。

    **为什么 BDF 优先**（与 :func:`_match_live_device` 的 ``device_id`` 优先不同）：
    成员的 ``device_id`` 来自**计划期快照**，而 discovery 在不同时刻读到的 serial
    可能不同 —— 派生出的名字会多出 / 少掉 serial 后缀（现场实测：计划里是
    ``d-0000_81_00_1``，执行期发现结果却是 ``d-0000_81_00_1-P020100300000142``）。
    按 ``device_id`` 精确匹配会把这种**正常差异**判成"成员不可见"，
    进而把一次成功的升级判死。BDF 来自 PCI 拓扑，两侧必然一致。
    """
    return match_by_identity(
        live_devices,
        device_id=member.device_id,
        pci_address=member.pci_address,
        serial=member.serial,
        pci_first=True,
    )


def _match_live_device(planned: Device, live_devices: list[Device]) -> Device | None:
    """在本次发现结果里找出**计划里那台**设备（§8 R1：BDF 才是身份锚点）。

    **为什么不能只比 ``device_id``**：``device_id`` 是按 ``BDF → serial → board_id``
    的**优先级派生**出来的名字。同一张卡，装了厂商 CLI 时读得到序列号，于是
    ``d-0000_c1_00_0-P020102200000017``；只读 ``lspci`` 时读不到，于是
    ``d-0000_c1_00_0``。两次发现路径不同 → 名字不同 → 但**是同一张卡**
    （``upsert_devices`` 的注释把这条讲透了，那里正是靠 ``(host_id, pci_address)``
    沿用了旧 ``device_id``）。

    执行期若只按名字找，就会把"计划里那台"判成"本次发现未包含"，
    整批卡在 ``FAILED_DISCOVERY/ABORTED``（表现：扫得出来、刷不动）。
    判据顺序与 :meth:`~firmware_manager.core.state.recovery` 的恢复定位**保持一致**：
    ``device_id`` → ``pci_address`` → ``serial``，拿到的就是同一张卡的当前快照。
    """
    return match_by_identity(
        live_devices,
        device_id=planned.device_id,
        pci_address=planned.pci_address,
        serial=planned.serial,
    )


def _relocated_after_flash(adapter: DeviceAdapter, planned: Device) -> Device | None:
    """刷写后重枚举重定位：老 BDF 在总线上消失了，但卡还在（PCIe Switch 刷完会重新枚举）。

    现场 2026-12-29 srv-010：Switch 固件升完 BDF 由 ``0000:23:00.0`` 变成新地址，
    ``lspci`` 上老 BDF 查不到 → 旧逻辑判 ``DEVICE_LOST``（CRITICAL），版本校验根本没跑。

    能力由 Adapter 声明（``relocate_after_flash``）：只有"BDF 可变"的品类才实现它，
    其余 Adapter 没有这个方法 → 返回 ``None``，存在性判据一字不改（fail-closed）。

    返回的快照只换了 **BDF 与随之派生的 ``device_id``**（§8：``device_id`` 由
    BDF → serial → board_id 派生，BDF 变了名字必然要变）。写回 ``self._live_device``
    后，升级后重发现（:func:`_match_live_device`）按**新 BDF** 精确命中 —— 不能靠
    序列号，它可能是多颗物料共用的出厂值 ``P020100110000000``。
    """
    locate = getattr(adapter, "relocate_after_flash", None)
    if not callable(locate):
        return None
    moved = locate(planned)
    if moved is None or moved.pci_address == planned.pci_address:
        return None
    return moved


def _coerce_rollback_path(value: object) -> RollbackPath:
    if isinstance(value, RollbackPath):
        return value
    try:
        return RollbackPath(str(value))
    except ValueError:
        return RollbackPath.NONE
