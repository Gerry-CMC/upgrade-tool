"""§17.1 检查项清单与阻断分级 + §17.3 重启前风险确认。

检查项一览（**硬阻断 = 永不可** ``--force`` **覆盖；软阻断 = 可显式覆盖但必须留痕**）：

=======================  ==========================  ====================
检查项                    失败错误码                  分级
=======================  ==========================  ====================
SSH 连通 / 认证            SSH_CONNECT_FAILED / AUTH_FAILED   硬
设备存在                   DEVICE_NOT_FOUND          硬
PCI 身份匹配               PCI_ID_MISMATCH / AMBIGUOUS_FIRMWARE_MATCH  硬
Controller Mode 匹配       CONTROLLER_MODE_MISMATCH  硬
cIndex 解析一致性          CONTROLLER_INDEX_DRIFT    硬
当前固件版本可解析         VERSION_UNPARSABLE        硬
目标固件存在 + SHA256      FW_MISSING / FW_SHA256_MISMATCH   硬
升级工具存在且可用         TOOL_MISSING              硬
下发工具副本哈希           TOOL_SHA256_MISMATCH      硬
权限                       PERM_DENIED               硬
计划一致性                 STALE_PLAN                硬
设备锁可获取               LOCK_HELD                 硬（禁 --force）
设备健康                   ARRAY_DEGRADED            软
磁盘空间                   NO_SPACE                  软
冲突任务                   TASK_CONFLICT             硬
=======================  ==========================  ====================

每项远程操作均受命令超时约束；整体预检设超时上限，超时按失败处理（§17.2）。

**工具版本不参与判定**（用户口径，2026-09-30）：只要求厂商工具**存在且可用**，
不比较版本高低。原先声明在 :data:`PREFLIGHT_ITEMS` 里的 ``tool_min_version``
（``TOOL_VERSION_TOO_LOW``）**从未被接线执行**，两个 Adapter 上的
``check_tool_version`` 也全仓零调用 —— 现按口径把两者一并停用（注释保留，不删），
并把 ``tool_exists`` 真正接到 :meth:`PreflightEngine._upgrade_checks` 上。
"""

from __future__ import annotations

import re
import shlex
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from ...config import Settings
from ...constants import (
    BACKUP_FILE_RUNNING_FW,
    BACKUP_FILE_RUNNING_FW_SHA256,
    BLOCKING_LEVEL_RANK,
    DEVICE_LOCK_META_NAME,
    ERROR_CODES,
    FORCEABLE_ERROR_CODES,
    PATH_SAFE_ID_PATTERN,
    UNHEALTHY_ARRAY_STATES,
    BlockingLevel,
    Component,
    ErrorCode,
    # 回滚功能已停用（2026-09-29）：RollbackPath 仅回滚预检使用，随之一并注释。
    # RollbackPath,
    TaskFsmState,
)
from ...core.models.adapter_result import AdapterResult, AdapterStatus
from ...core.models.device import Device
from ...core.models.host import Host
from ...core.models.manifest import FirmwareManifest
from ...core.models.plan import UpgradePlanEntry
from ...core.models.task import UpgradeTask

# ``version_compare`` 已随版本相关预检项一并停用（V1.25）—— 恢复任一项时记得加回：
# from ...versioning import version_compare

if TYPE_CHECKING:
    from ...database.repository import Repository
    from ...paths import Layout
    from ...transport.executor import RemoteExecutor

__all__ = ["PreflightCheck", "PreflightEngine", "PreflightItem", "PreflightReport"]


class RebootRiskFactor(str, Enum):
    """§17.3 重启前风险因子。"""

    BOOT_DEVICE = "BOOT_DEVICE"
    OOB_MANAGEMENT_PORT = "OOB_MANAGEMENT_PORT"
    ACTIVE_SESSIONS = "ACTIVE_SESSIONS"
    ACTIVE_MOUNTS = "ACTIVE_MOUNTS"
    MULTIPATH_ACTIVE = "MULTIPATH_ACTIVE"
    UNKNOWN_BOOT_DEVICE = "UNKNOWN_BOOT_DEVICE"


@dataclass(frozen=True, slots=True)
class PreflightItem:
    """一条预检项与其失败错误码、阻断级别（分级由 §19.3 字典决定，不由调用方判断）。

    ``detail`` 是**检查函数自己拼出的现场明细**（谁在挡、差在哪、路径是什么）。
    它不进 §19.3 字典、不参与分级，只用于报告与界面文案 —— 错误码回答"哪一类问题"，
    ``detail`` 回答"这一次具体是什么"。两者都到齐才能不让人回源码猜。
    """

    name: str
    error_code: ErrorCode
    blocking: BlockingLevel
    detail: str = ""

    @property
    def is_soft(self) -> bool:
        return self.blocking is BlockingLevel.SOFT


#: §17.1 表格的声明式镜像：新增检查项先改这里，再实现 :class:`PreflightCheck`。
PREFLIGHT_ITEMS: tuple[PreflightItem, ...] = (
    # ⚠️ 下面这 5 项**从未接线执行** —— 2026-09-30 清理时确认：全仓既没有对应的
    # ``_check_*`` 实现，也不在 :meth:`PreflightEngine._upgrade_checks` 里，
    # 而文件头 §17.1 表却把它们列为"硬阻断"。留着的唯一后果是
    # **让人以为门禁在生效**（这正是本项目反复出现的一类病）。
    # 按"停用不删"惯例注释保留，并写明**真正负责这一件事的是谁**：
    #
    # PreflightItem("ssh_connect", ErrorCode.SSH_CONNECT_FAILED, BlockingLevel.HARD),
    #   → 连接层：core/discovery/engine.py（发现期）与 runner（执行期构造会话）。
    # PreflightItem("auth", ErrorCode.AUTH_FAILED, BlockingLevel.HARD),
    #   → 同上（runner 构造 SSH 会话失败即 AUTH_FAILED）。
    # PreflightItem("tool_copy_sha256", ErrorCode.TOOL_SHA256_MISMATCH, BlockingLevel.HARD),
    #   → ⚠️ **这是真缺口，不是"别处做了"**：传送后只复算了**固件镜像**的哈希，
    #     厂商工具副本从未复算，TOOL_SHA256_MISMATCH 全仓**没有产出点**。
    #     要真加这道门禁得先补实现（上传工具后回读哈希），别只是把注释去掉。
    # PreflightItem("permission", ErrorCode.PERM_DENIED, BlockingLevel.HARD),
    #   → 各 Adapter 解释厂商命令的返回（permission denied）后映射，不是预检项。
    # PreflightItem("controller_index", ErrorCode.CONTROLLER_INDEX_DRIFT, BlockingLevel.HARD),
    #   → adapters/command_driven.py 解析期 + runner 在 PRE_FLASH 段的 drift 复校。
    PreflightItem("device_exists", ErrorCode.DEVICE_NOT_FOUND, BlockingLevel.HARD),
    PreflightItem("pci_identity", ErrorCode.PCI_ID_MISMATCH, BlockingLevel.HARD),
    PreflightItem("match_unambiguous", ErrorCode.AMBIGUOUS_FIRMWARE_MATCH, BlockingLevel.HARD),
    PreflightItem("controller_mode", ErrorCode.CONTROLLER_MODE_MISMATCH, BlockingLevel.HARD),
    # ``version_parsable`` 已停用（V1.25，用户口径"删除所有版本对比校验"）：
    # 设备当前版本读不到 / 解不出**不再硬阻断**，报告里该字段留空即可。
    # 按"停用不删"惯例注释保留，不要重新接线。
    # PreflightItem("version_parsable", ErrorCode.VERSION_UNPARSABLE, BlockingLevel.HARD),
    PreflightItem("firmware_exists", ErrorCode.FW_MISSING, BlockingLevel.HARD),
    PreflightItem("firmware_sha256", ErrorCode.FW_SHA256_MISMATCH, BlockingLevel.HARD),
    PreflightItem("tool_exists", ErrorCode.TOOL_MISSING, BlockingLevel.HARD),
    # 断电冷启动通道（2026-10-19 新增，JOB-20261019T075812 现场）：
    # 计划盖了 power_cycle_after_upgrade 的设备，刷后必须能下发一条冷启动命令。
    # 主控带外（BMC）与被控机本地 KCS 两条都没有时，刷写注定"写进去、激不活"，
    # 而冷启动是刷后**唯一**的激活动作 —— 必须在刷写前硬阻断（见
    # PreflightEngine._check_cold_boot_channel 的完整理由）。
    PreflightItem(
        "cold_boot_channel",
        ErrorCode.COLD_BOOT_CHANNEL_UNAVAILABLE,
        BlockingLevel.HARD,
    ),
    # ``tool_min_version`` / ``TOOL_VERSION_TOO_LOW`` 已停用（用户口径 2026-09-30）：
    # 工具版本不参与判定，只要存在且可用即可。该声明此前也**从未被接线**执行，
    # 留着只会让人以为门禁在生效。按"停用不删"惯例注释保留，不要重新接线。
    # PreflightItem("tool_min_version", ErrorCode.TOOL_VERSION_TOO_LOW, BlockingLevel.HARD),
    # ``product_command``：厂商工具下发点绕过了产品表登记的 ``upgrade_command``
    # （2026-09-30 补进表里）。此前它**只接线、没声明**，于是 ``_Fn`` 查不到
    # 这一项、把它的错误码兜底成了 ``ROLLBACK_PRECHECK_FAILED``（见 ``_Fn.__init__``），
    # 分级与文案都跟着错了 —— 这才是"表里没有"的真正代价。
    PreflightItem("product_command", ErrorCode.PRODUCT_COMMAND_DRIFT, BlockingLevel.HARD),
    #     PreflightItem("rollback_artifact", ErrorCode.ROLLBACK_NO_ARTIFACT, BlockingLevel.SOFT),
    PreflightItem("plan_consistency", ErrorCode.STALE_PLAN, BlockingLevel.HARD),
    PreflightItem("device_lock", ErrorCode.LOCK_HELD, BlockingLevel.HARD_NO_FORCE),
    PreflightItem("array_health", ErrorCode.ARRAY_DEGRADED, BlockingLevel.SOFT),
    PreflightItem("disk_space", ErrorCode.NO_SPACE, BlockingLevel.SOFT),
    PreflightItem("task_conflict", ErrorCode.TASK_CONFLICT, BlockingLevel.HARD),
)


@dataclass(frozen=True, slots=True)
class PreflightReport:
    """预检结果：硬阻断 / 软阻断 / 告警分组，供 ``--force`` 决策与报告输出。"""

    hard_failures: tuple[PreflightItem, ...] = ()
    soft_failures: tuple[PreflightItem, ...] = ()
    warnings: tuple[PreflightItem, ...] = ()
    overridden: tuple[PreflightItem, ...] = ()
    timed_out: bool = False

    @property
    def blocked(self) -> bool:
        """硬阻断存在 → 一定 BLOCKED；软阻断未被显式覆盖 → 默认 BLOCKED。"""
        return bool(self.hard_failures) or bool(self.soft_failures)

    @property
    def forceable_codes(self) -> tuple[ErrorCode, ...]:
        return tuple(item.error_code for item in self.soft_failures)

    @property
    def all_failures(self) -> tuple[PreflightItem, ...]:
        return (*self.hard_failures, *self.soft_failures)

    @property
    def failures_for_log(self) -> tuple[PreflightItem, ...]:
        """写入 ``preflight.log`` 的失败项（含被覆盖项 —— **覆盖不等于不失败**，§17.1）。"""
        return (*self.hard_failures, *self.soft_failures, *self.overridden)

    def describe(self) -> str:
        """人类可读摘要（CLI 输出 / 日志 message 字段 / 界面闭环行共用）。

        **必须带出每项的 ``detail``**：只拼错误码时，界面上是
        "硬阻断：TASK_CONFLICT"这种必须回源码才知道在问什么的信息，而检查函数
        明明已经把冲突 Task 的 ID 拼进了 ``detail`` —— 展示层把它丢掉，等于
        把"一跳能看到的结论"降级成"要下钻数据库才能看到的结论"。

        ⚠️ **``warnings`` 也算内容**（V1.25 修正）：原实现在"没有硬/软阻断"时
        直接返回 ``"预检通过"``，把 ``warnings`` 整组丢掉 —— 于是
        ``ARRAY_DEGRADED`` 降为告警之后，用户**根本看不到**那条告警
        （"只记告警"变成"什么都不记"）。现在只有**确实没有任何内容**时才返回
        ``"预检通过"``，有告警时写成 ``"预检通过；告警：…"``。
        """
        blocking = bool(self.hard_failures or self.soft_failures or self.overridden)
        if not blocking and not self.warnings and not self.timed_out:
            return "预检通过"
        parts: list[str] = []
        for label, items in (
            ("硬阻断", self.hard_failures),
            ("软阻断", self.soft_failures),
            ("已覆盖", self.overridden),
            ("告警", self.warnings),
        ):
            if items:
                parts.append(f"{label}：" + "、".join(_render_item(item) for item in items))
        if self.timed_out:
            parts.append("整体预检超时（按失败处理）")
        text = "；".join(parts)
        if not blocking and not self.timed_out:
            text = f"预检通过；{text}"
        # 明细要看得见，但不能长到撑爆界面/``job.log`` 的单行：真超长时截断并留标记。
        return text if len(text) <= _DESCRIBE_MAX_CHARS else f"{text[:_DESCRIBE_MAX_CHARS]}…"


class PreflightCheck:
    """单项检查协议：返回 :class:`AdapterResult`，禁止抛裸异常（约束 6）。"""

    item: PreflightItem

    def run(self) -> AdapterResult:  # pragma: no cover - 协议声明
        raise NotImplementedError


def _locked_package(entry: UpgradePlanEntry, component: Component) -> Any | None:
    """本条计划里该**组件**锁定的包（``None`` = 该组件没点名包，本项不判）。

    逐组件取而不是取"主体"：同升时 CPLD 与固件各锁各的包，拿主体的包去比另一个组件
    就是错位的判据。``entry.components`` 是唯一真源。
    """
    return next((item for item in entry.components if item.component is component), None)


class PreflightEngine:
    """升级预检编排。

    设计要点（为什么不是"一堆 if 检查"）：

    * **声明式清单是唯一真相**：哪一项检查、失败映射到哪个错误码、属硬还是软，
      全部取自 :data:`PREFLIGHT_ITEMS` 与 §19.3 字典；本类只负责"跑哪几项、怎么分组"。
      新增检查项时改表 + 实现对应 ``_check_*``，不需要动分组逻辑；
    * **分级不由调用方判断**：某项失败报软还是硬，由 ``ERROR_CODES[code].blocking`` 决定，
      避免"同一错误码在两个调用点被判成不同级别"；
    * **覆盖必须留痕且不可越界**：``forced_codes`` 只接受
      :data:`~firmware_manager.constants.FORCEABLE_ERROR_CODES`（恰为三个 SOFT 码）；
      硬阻断码混入即抛错 —— 这是约束 7 的第二层防护，即便 CLI 层漏判也拦得住。
    """

    def __init__(
        self,
        *,
        settings: Settings,
        layout: Layout | None = None,
        repository: Repository | None = None,
        executor: RemoteExecutor | None = None,
        firmware_paths: Mapping[Component, Path] | None = None,
        rollback_image_path: Path | None = None,
        adapter: object | None = None,
        product: object | None = None,
        host_facts: dict[str, dict[str, object]] | None = None,
    ) -> None:
        self._settings = settings
        self._layout = layout
        self._repository = repository
        self._executor = executor
        #: 本设备即将使用的 Adapter 与它在产品表里的那一行（由 ``TaskRunner`` 注入）。
        #: 只在"产品表给了 ``upgrade_command``"时才参与判定，见
        #: :meth:`_check_product_command` —— 那是唯一能回答"实现真会用表里的命令吗"
        #: 的地方（静态校验没有 Adapter 实例，给不出这个结论）。
        self._adapter = adapter
        self._product = product
        #: 本次待刷**各组件**包的绝对路径（`Component` → 路径），由
        #: :class:`~firmware_manager.firmware_repo.FirmwareRepository`
        #: 逐组件解析后注入 —— 同升时两个组件各一份包，"哪个文件属于哪个组件"必须逐
        #: 组件给：拿主体那份路径去核 CPLD 的哈希，等于用固件的文件判 CPLD（必然误报）。
        #: 解析后注入。为什么不在本类里拼路径：仓库根与 ``source_path`` 的权威在 Repository，
        #: 且它的 ``_resolve`` 内含"不得越出仓库根"的路径穿越防护（§18）。
        #: 在这里再实现一遍等于把安全边界复制成两份，必然漂移。
        self._firmware_paths = dict(firmware_paths or {})
        #: 仓库备用镜像绝对路径（同上，来自 ``FirmwareRepository.rollback_image``）。
        self._rollback_image_path = rollback_image_path
        #: **主机级只读事实缓存**（同一 Job 内多设备共享，见
        #: :meth:`_check_disk_space` / :meth:`_check_tool_exists`）。
        #: 键是 ``host_id``，值里只放**幂等只读**的事实（磁盘余量、工具探测结论）；
        #: 冷启动通道 / BMC 探测**绝不**缓存 —— 见 :meth:`_check_cold_boot_channel`。
        self._host_facts = host_facts if host_facts is not None else {}

    # ==================================================================
    # 升级预检（§17.1）
    # ==================================================================
    def run_upgrade_preflight(
        self,
        *,
        host: Host,
        device: Device,
        task: UpgradeTask,
        entry: UpgradePlanEntry,
        firmware: FirmwareManifest,
        firmware_manifests: Iterable[FirmwareManifest] = (),
        forced_codes: frozenset[ErrorCode] = frozenset(),
    ) -> PreflightReport:
        """§17.1 全量预检（每项受命令超时约束，整体设 ``preflight_timeout``）。

        ``forced_codes`` 中的**软**错误码被记为 ``overridden`` 并留痕；传入硬阻断码
        由调用方在 CLI 层拒绝，本引擎亦二次拒绝（不信任上层）。

        实现说明：所有可离线判定的检查（身份、版本、计划、哈希、固件）都在本地完成，
        远程只读检查（工具存在性/版本、cIndex 解析、健康、空间）通过 Adapter 完成 ——
        本方法因此**不抛异常**，任一检查异常一律映射为 ``INFORMATIONAL`` 之外的
        对应错误码并计入失败，而不是让整批升级因单台设备的解析 bug 崩溃。
        """
        self.reject_hard_force(forced_codes)

        deadline = time.monotonic() + self._settings.timeout.preflight_timeout
        failures: list[PreflightItem] = []

        for check in self._upgrade_checks(
            host=host,
            device=device,
            task=task,
            entry=entry,
            firmware=firmware,
            firmware_manifests=firmware_manifests,
        ):
            if time.monotonic() > deadline:
                # 整体超时按失败处理（§17.2 看门狗）：宁可不刷，不可半程开刷。
                # 这里的错误码沿用 TASK_CONFLICT（该出口的本意是"未能完成预检"），
                # 但它的**语义不是冲突** —— 必须靠 detail 把真因说清，否则界面会把
                # "超时"显示成"本地存在冲突任务"，人去查库里根本没有残任务。
                return PreflightReport(
                    hard_failures=(
                        *failures,
                        _item(
                            "task_conflict",
                            ErrorCode.TASK_CONFLICT,
                            detail=(
                                f"整体预检超时（上限 {self._settings.timeout.preflight_timeout}s），"
                                "并非库中存在冲突任务；已完成的检查项未发现问题"
                            ),
                        ),
                    ),
                    timed_out=True,
                )
            result = self._safe(check)
            if result is None:
                continue
            item = _item_for(check.item.name, result.error_code, detail=result.message)
            if item is not None:
                failures.append(item)

        return self._group(failures, forced_codes)

    def _upgrade_checks(
        self,
        *,
        host: Host,
        device: Device,
        task: UpgradeTask,
        entry: UpgradePlanEntry,
        firmware: FirmwareManifest,
        firmware_manifests: Iterable[FirmwareManifest] = (),
    ) -> list[PreflightCheck]:
        """按 §17.1 表格顺序构造检查序列（顺序即报告输出顺序）。

        **顺序语义**：先连接、再身份、再版本与文件、最后资源类。
        资源类检查（锁 / 空间 / 健康）排在最后，避免"设备根本不存在"时
        还去目标机上跑一堆命令。

        与**锁定包**有关的三项（``match_unambiguous`` / ``firmware_exists`` /
        ``firmware_sha256``）**逐组件**展开（组件同升，2026-10-16）：只查主体那一份，
        会让"CPLD 包缺失 / 计划后被换"静默漏过。同一错误码的多条失败由
        ``_dedupe`` 合并明细，不丢现场。``firmware_manifests`` 为空时退回单值主体
        （旧调用方 / 单测）。
        """
        locked = tuple(firmware_manifests) or (firmware,)
        return [
            _Fn("device_exists", lambda: self._check_device_exists(device=device, task=task)),
            _Fn(
                "pci_identity",
                lambda: self._check_pci_identity(device=device, task=task, entry=entry),
            ),
            *[
                _Fn(
                    "match_unambiguous",
                    lambda item=item: self._check_unambiguous(entry=entry, firmware=item),
                )
                for item in locked
            ],
            _Fn("controller_mode", lambda: self._check_controller_mode(device=device, entry=entry)),
            # ``version_parsable`` 已停用（V1.25）—— 见 ``PREFLIGHT_ITEMS`` 里的说明。
            # _Fn("version_parsable", lambda: self._check_version_parsable(device=device, task=task)),
            _Fn(
                "product_command", lambda: self._check_product_command(self._adapter, self._product)
            ),
            # 厂商工具**存在且可用**（只判这一件事，不判版本 —— 用户口径 2026-09-30）。
            # 本项此前只在表里声明、没有接线：工具在发现期被删/被换掉时，
            # 预检放行、直到下发命令才炸，现场只能看到一条厂商工具自己的报错。
            _Fn(
                "tool_exists",
                lambda: self._check_tool_exists_cached(host=host, adapter=self._adapter),
            ),
            # 冷启动通道：只对声明了 power_cycle_after_upgrade 的条目生效。
            _Fn(
                "cold_boot_channel",
                lambda: self._check_cold_boot_channel(host=host, entry=entry),
            ),
            *[
                _Fn("firmware_exists", lambda item=item: self._check_firmware_exists(firmware=item))
                for item in locked
            ],
            *[
                _Fn(
                    "firmware_sha256",
                    lambda item=item: self._check_firmware_sha256(entry=entry, firmware=item),
                )
                for item in locked
            ],
            _Fn(
                "plan_consistency",
                lambda: self._check_plan_consistency(entry=entry, device=device, task=task),
            ),
            #             _Fn("rollback_artifact", lambda: self._check_rollback_artifact(entry=entry, task=task)),
            _Fn(
                "task_conflict",
                lambda: self._check_task_conflict(host=host, device=device, task=task),
            ),
            _Fn("device_lock", lambda: self._check_device_lock(host=host, device=device)),
            _Fn("array_health", lambda: self._check_array_health(device=device)),
            _Fn("disk_space", lambda: self._check_disk_space(host=host)),
        ]

    # ==================================================================
    # 回滚预检（§17.2）
    # ==================================================================
    #     def run_rollback_preflight(
    #         self, *, host: Host, device: Device, task: UpgradeTask, firmware: FirmwareManifest
    #     ) -> PreflightReport:
    #         """§17.2 独立回滚预检：任一不通过 → 直接 ``ROLLBACK_FAILED``，等待人工介入。

    #         必检：SSH 连通、设备存在、PCI 身份、**固件版本 == original_version**、
    #         **走 bank 路径时 ``backup_bank_version == original_version``**、回滚固件 SHA256、
    #         工具存在与版本、权限、硬件健康、磁盘空间、cIndex 重新解析一致。

    #         与升级预检的三点差异（不可照搬）：

    #         1. **固件版本是硬条件且比的是 ``original_version``**，不是 ``target_version`` ——
    #            回滚的目标是"回到刷之前"，版本比对基线必须是原始版本快照（§10.3 R29）；
    #         2. **无固件直接失败**，不存在"软阻断 + force 继续"一说：没有回滚固件就没有回滚，
    #            这里若允许 force，等于允许一次"必然失败的刷写"（ROLLBACK_NO_ARTIFACT 归硬淘汰）；
    #         3. 镜像若**重新上传**（§15.1 第 4 步要求重传），本地文件须存在且哈希可算。
    #         """
    #         deadline = time.monotonic() + self._settings.timeout.preflight_timeout
    #         failures: list[PreflightItem] = []

    #         checks: list[PreflightCheck] = [
    #             _Fn("device_exists", lambda: self._check_device_exists(device=device, task=task)),
    #             _Fn(
    #                 "pci_identity",
    #                 lambda: self._check_pci_identity_raw(device=device, task=task),
    #             ),
    #             _Fn("rollback_artifact", lambda: self._check_rollback_ammo(task=task, firmware=firmware)),
    #             _Fn("rollback_version", lambda: self._check_rollback_version(task=task, firmware=firmware)),
    #             _Fn(
    #                 "rollback_bank_version",
    #                 lambda: self._check_backup_bank_version(device=device, task=task),
    #             ),
    #             _Fn("firmware_sha256", lambda: self._check_rollback_image_hash(task=task, firmware=firmware)),
    #             _Fn("array_health", lambda: self._check_array_health(device=device)),
    #             _Fn("disk_space", lambda: self._check_disk_space(host=host)),
    #             _Fn("controller_index", lambda: self._check_controller_index(host=host, device=device)),
    #         ]

    #         for check in checks:
    #             if time.monotonic() > deadline:
    #                 return PreflightReport(
    #                     hard_failures=(
    #                         *failures,
    #                         _item("rollback_precheck_timeout", ErrorCode.ROLLBACK_PRECHECK_FAILED),
    #                     ),
    #                     timed_out=True,
    #                 )
    #             result = self._safe(check)
    #             if result is None:
    #                 continue
    # §17.2：回滚预检任一不通过一律硬性失败 —— 不存在软阻断/force 语义。
    # ROLLBACK_PRECHECK_FAILED 是"某个具体原因"的聚合出口，用于报告与状态机归因。
    #             item = _item_for(check.item.name, result.error_code) or _item(
    #                 check.item.name, ErrorCode.ROLLBACK_PRECHECK_FAILED
    #             )
    #             failures.append(item)

    #         return PreflightReport(hard_failures=tuple(failures))

    # ==================================================================
    # 重启前风险确认（§17.3）
    # ==================================================================
    def reboot_risk_confirm(
        self, *, host: Host, device: Device, task: UpgradeTask
    ) -> set[RebootRiskFactor]:
        """§17.3 因子采集：启动盘 / 带外管理口 / 活动会话 / 活动挂载 / 多路径。

        命中任一 → ``risk_level`` 升 ``high`` 并在报告中高亮留痕；**不再逐台阻断**，
        确认已收敛为执行前的一次性整体弹窗（含高风险台数统计）。

        **未采集到即"无风险"是错误推理**：启动盘状态未知（``unknown``）必须
        按"是启动盘"处理（保守 fail-safe，§17.3 第 1 条）。因此这里在
        ``is_boot_device != "no"`` 时即报 ``BOOT_DEVICE`` / ``UNKNOWN_BOOT_DEVICE``，
        而非等确认。
        """
        factors: set[RebootRiskFactor] = set()

        # ① 启动盘判定（采集失败按 true 处理）
        if device.is_boot_device == "yes":
            factors.add(RebootRiskFactor.BOOT_DEVICE)
        elif device.is_boot_device != "no":
            factors.add(RebootRiskFactor.UNKNOWN_BOOT_DEVICE)

        # ② 带外管理口判定：SSH 所走网口与本设备为同一物理口 → 重启即失联。
        #    用 Adapter 采集的元数据判断（`host.bmc_address` 存在说明有带外通道可用，
        #    是"改用带外"的前提；本机 NIC 与 target NIC 同口则命中）。
        if _shares_out_of_band_port(host=host, device=device):
            factors.add(RebootRiskFactor.OOB_MANAGEMENT_PORT)

        # ③ 会话与业务：登录会话、活动挂载、NFS/iSCSI 多路径。
        facts = self._collect_reboot_facts(host=host, device=device)
        if facts.get("active_sessions"):
            factors.add(RebootRiskFactor.ACTIVE_SESSIONS)
        if facts.get("active_mounts"):
            factors.add(RebootRiskFactor.ACTIVE_MOUNTS)
        if facts.get("multipath_active"):
            factors.add(RebootRiskFactor.MULTIPATH_ACTIVE)

        return factors

    @staticmethod
    def reject_hard_force(codes: frozenset[ErrorCode]) -> None:
        """硬阻断码出现在 ``--force`` 集合中即拒绝启动（约束 7，双层防护）。

        为什么是"拒绝启动"而不是"忽略该码"：静默忽略会把用户的误解变成
        "我明明 force 了却还是失败"的困惑；直接报错则清楚指出
        "这个码在任何参数下都不可覆盖"。
        """
        illegal = sorted(code.value for code in codes if code not in FORCEABLE_ERROR_CODES)
        if illegal:
            msg = (
                f"以下错误码属硬阻断，永不可 --force 覆盖：{illegal}；"
                f"可覆盖集合固定为 {sorted(c.value for c in FORCEABLE_ERROR_CODES)}（§17.1 约束 7）"
            )
            raise ValueError(msg)

    # ==================================================================
    # 分组
    # ==================================================================
    def _group(
        self, failures: list[PreflightItem], forced_codes: frozenset[ErrorCode]
    ) -> PreflightReport:
        """按阻断级别分组，并把被显式覆盖的软阻断移入 ``overridden``。

        ``overridden`` 的项**同时保留在 ``soft_failures`` 语义里**吗？不保留 ——
        ``soft_failures`` 表示"仍在拦路"，已覆盖的项不再拦路，否则 ``blocked``
        恒为 True，``--force`` 就永远无效了。但覆盖事实必须能从报告里读出
        （:attr:`PreflightReport.overridden`），Job 层据此写 ``force_overrides[]``。
        """
        hard: list[PreflightItem] = []
        soft: list[PreflightItem] = []
        warnings: list[PreflightItem] = []
        overridden: list[PreflightItem] = []

        for item in _dedupe(failures):
            if item.blocking is BlockingLevel.SOFT and item.error_code in forced_codes:
                overridden.append(item)
                continue
            if item.is_soft:
                soft.append(item)
            elif item.blocking is BlockingLevel.WARNING:
                warnings.append(item)
            else:
                hard.append(item)

        return PreflightReport(
            hard_failures=tuple(hard),
            soft_failures=tuple(soft),
            warnings=tuple(warnings),
            overridden=tuple(overridden),
        )

    # ==================================================================
    # 单项检查实现（返回 ``None`` = 通过）
    # ==================================================================
    @staticmethod
    def _safe(check: PreflightCheck) -> AdapterResult | None:
        """执行单项检查并把异常收敛为 ``AdapterResult``（约束 6：禁止裸异常穿透）。"""
        try:
            return check.run()
        except Exception as exc:
            return AdapterResult.failed(
                check.item.error_code,
                f"预检项 {check.item.name} 执行异常：{type(exc).__name__}: {exc}"[:4000],
            )

    # ---- 身份 / 匹配 ----
    @staticmethod
    def _check_device_exists(*, device: Device, task: UpgradeTask) -> AdapterResult | None:
        """设备存在（§17.1）：能不能按**稳定身份**定位到这台设备。

        **判"是不是同一台"只认 BDF / serial，不认 ``device_id``**：``device_id``
        是按 ``BDF → serial → board_id`` **派生**的名字，而 ``upsert_devices``
        让同一 ``(host_id, pci_address)`` 沿用旧名字。于是"上次扫描没读到序列号、
        这次读到了"会让 Task 快照的名字与实测派生的名字不同 —— 而那是同一张卡。
        按名字判等会把它整批判成 ``DEVICE_NOT_FOUND``（症状：扫得出来、刷不动）。

        ``serial`` 两边都有时必须一致；只有一边有时按"无从比对"放行（此时 BDF 已一致）。
        """
        if not device.device_id:
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND, "设备无稳定身份（device_id 缺失）"
            )
        if not (device.pci_address or device.serial or device.device_id):
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND,
                f"无法按 BDF / serial 定位设备：{device.device_id}",
            )
        if task.device_id == device.device_id:
            return None
        # 名字不同 → 回头按稳定身份核对，核对得上就是同一台设备
        if task.pci_address and device.pci_address:
            if _norm(task.pci_address) != _norm(device.pci_address):
                return AdapterResult.failed(
                    ErrorCode.DEVICE_NOT_FOUND,
                    f"Task 绑定 BDF {task.pci_address} 与实测 {device.pci_address} 不一致"
                    f"（{task.device_id} / {device.device_id}）",
                )
            if task.serial and device.serial and _norm(task.serial) != _norm(device.serial):
                return AdapterResult.failed(
                    ErrorCode.DEVICE_NOT_FOUND,
                    f"Task 绑定 serial {task.serial} 与实测 {device.serial} 不一致"
                    f"（BDF 相同但卡不同：{task.device_id} / {device.device_id}）",
                )
            return None
        if task.serial and device.serial and _norm(task.serial) == _norm(device.serial):
            return None
        return AdapterResult.failed(
            ErrorCode.DEVICE_NOT_FOUND,
            f"Task 绑定设备 {task.device_id} 与实测设备 {device.device_id} 不一致"
            "（BDF / serial 均无法确认是同一台）",
        )

    @staticmethod
    def _check_pci_identity(
        *, device: Device, task: UpgradeTask, entry: UpgradePlanEntry
    ) -> AdapterResult | None:
        """PCI 身份三方一致性：Task 快照 == 实时设备 == 计划条目（§17.1 / §11.3 ②）。"""
        result = PreflightEngine._check_pci_identity_raw(device=device, task=task)
        if result is not None:
            return result
        if entry.pci_address and device.pci_address and entry.pci_address != device.pci_address:
            return AdapterResult.failed(
                ErrorCode.PCI_ID_MISMATCH,
                f"计划 BDF {entry.pci_address} 与实时 BDF {device.pci_address} 不符",
            )
        if entry.serial and device.serial and entry.serial != device.serial:
            return AdapterResult.failed(
                ErrorCode.PCI_ID_MISMATCH,
                f"计划 serial {entry.serial} 与实时 serial {device.serial} 不符",
            )
        return None

    @staticmethod
    def _check_pci_identity_raw(*, device: Device, task: UpgradeTask) -> AdapterResult | None:
        """Task 快照 vs 实时设备（计划条目参与与否由调用方决定）。"""
        if task.pci_address and device.pci_address and task.pci_address != device.pci_address:
            return AdapterResult.failed(
                ErrorCode.PCI_ID_MISMATCH,
                f"Task 快照 BDF {task.pci_address} 与实时 BDF {device.pci_address} 不符",
            )
        if task.serial and device.serial and task.serial != device.serial:
            return AdapterResult.failed(
                ErrorCode.PCI_ID_MISMATCH,
                f"Task 快照 serial {task.serial} 与实时 serial {device.serial} 不符",
            )
        if not device.pci_address and not device.serial and not device.board_id:
            return AdapterResult.failed(
                ErrorCode.PCI_ID_MISMATCH,
                f"设备 {device.device_id} 无任何 PCI 身份字段可供比对",
            )
        return None

    @staticmethod
    def _check_unambiguous(
        *, entry: UpgradePlanEntry, firmware: FirmwareManifest
    ) -> AdapterResult | None:
        # 逐组件：比的是**这个组件的** Manifest 与计划里该组件锁定的包。旧写法只取主体
        # （``firmware_subject``），同升时 CPLD 那一份永远得不到比对。
        locked_package = _locked_package(entry, firmware.component)
        locked = locked_package.manifest_id if locked_package is not None else None
        if locked and firmware.id and locked != firmware.id:
            return AdapterResult.failed(
                ErrorCode.AMBIGUOUS_FIRMWARE_MATCH,
                f"计划锁定 {locked}，实时解析为 {firmware.id}（禁止自动改选）",
            )
        return None

    @staticmethod
    def _check_controller_mode(*, device: Device, entry: UpgradePlanEntry) -> AdapterResult | None:
        if entry.controller_mode.value == "UNKNOWN" or device.controller_mode.value == "UNKNOWN":
            return None
        if entry.controller_mode is not device.controller_mode:
            return AdapterResult.failed(
                ErrorCode.CONTROLLER_MODE_MISMATCH,
                f"计划模式 {entry.controller_mode.value} 与实时模式 {device.controller_mode.value} 不符"
                "（RAID/IT 固件包不通用，典型错刷源）",
            )
        return None

    # ---- 版本 ----
    #     @staticmethod
    #     def _check_version_parsable(*, device: Device, task: UpgradeTask) -> AdapterResult | None:
    #         """当前固件版本可解析（**已停用**，V1.25）。
    #
    #         用户口径"删除所有版本对比校验"：版本读不到 / 解不出不再硬阻断刷写。
    #         报告里 `current_version` 留空即可 —— 版本高低本就不决定动作（V1.14），
    #         再拿"读不出来"拦一次，只会让一次读取失败变成整批做不了事。
    #         刷写后的版本验证（`VerifyEngine.compare_version`）仍是成败判据，
    #         它比的是**刷完之后**的实测版本，与本项无关。
    #         """
    #         version = device.firmware_version or task.current_version
    #         if not version:
    #             return AdapterResult.failed(
    #                 ErrorCode.VERSION_UNPARSABLE, "当前固件版本采集为空（fail-closed，不猜测）"
    #             )
    #         probe = version_compare(version, version)
    #         if probe.error_code is not None:
    #             return AdapterResult.failed(
    #                 ErrorCode.VERSION_UNPARSABLE, f"当前固件版本串无法解析：{version!r}"
    #             )
    #         return None

    # ---- 固件文件 ----
    def _check_firmware_exists(self, *, firmware: FirmwareManifest) -> AdapterResult | None:
        local = self._local_firmware(firmware)
        if local is None:
            return AdapterResult.failed(
                ErrorCode.FW_MISSING,
                f"目标固件不存在或未注入仓库路径：{firmware.firmware.file}"
                f"（Manifest {firmware.id}）",
            )
        return None

    def _check_firmware_sha256(
        self, *, entry: UpgradePlanEntry, firmware: FirmwareManifest
    ) -> AdapterResult | None:
        from ...hashing import sha256_file

        local = self._local_firmware(firmware)
        if local is None:
            return None  # 文件缺失已由 firmware_exists 报出，避免重复归因
        actual = sha256_file(local)
        if firmware.firmware.sha256 and actual.lower() != firmware.firmware.sha256.lower():
            return AdapterResult.failed(
                ErrorCode.FW_SHA256_MISMATCH,
                f"本地固件哈希不符：期望 {firmware.firmware.sha256}，实测 {actual}",
            )
        # 同 ``_check_unambiguous``：逐组件取该组件锁定的哈希（同升时各查一份）。
        locked_package = _locked_package(entry, firmware.component)
        locked_sha = locked_package.image_sha256 if locked_package is not None else None
        if locked_sha and actual.lower() != locked_sha.lower():
            return AdapterResult.failed(
                ErrorCode.FW_SHA256_MISMATCH,
                f"固件已被换包：计划锁定 {locked_sha}，实测 {actual}",
            )
        return None

    def _local_firmware(self, firmware: FirmwareManifest) -> Path | None:
        """解析该**组件**固件的绝对路径：优先用注入值，其次回退到 ``source_path`` 同级目录。

        ⚠️ 注入值按 ``firmware.component`` 取 —— 同升时两个组件各一份包，用主体那份
        路径去核 CPLD 的哈希，等于"拿固件的文件判 CPLD"（必然误报）。

        回退分支是为了让"只用 Manifest 对象"的调用方（单测、dry-run、Library 用法）
        也能工作；生产链路由 ``FirmwareRepository.locate`` 注入，安全边界不在此处。
        """
        injected = self._firmware_paths.get(firmware.component)
        if injected is not None:
            return injected if injected.is_file() else None
        if not firmware.firmware.file:
            return None
        candidate = Path(firmware.firmware.file)
        if candidate.is_absolute():
            return candidate if candidate.is_file() else None
        base = Path(firmware.source_path).parent if firmware.source_path else Path.cwd()
        resolved = base / candidate
        return resolved if resolved.is_file() else None

    #     def _local_rollback_image(self, firmware: FirmwareManifest) -> Path | None:
    #         """仓库回滚镜像绝对路径（``rollback.firmware_file`` 经 Repository 解析）。"""
    #         if self._rollback_image_path is not None:
    #             return self._rollback_image_path if self._rollback_image_path.is_file() else None
    #         if not firmware.rollback.firmware_file:
    #             return None
    #         candidate = Path(firmware.rollback.firmware_file)
    #         if candidate.is_absolute():
    #             return candidate if candidate.is_file() else None
    #         base = Path(firmware.source_path).parent if firmware.source_path else Path.cwd()
    #         resolved = base / candidate
    #         return resolved if resolved.is_file() else None

    # ---- 计划一致性 ----
    @staticmethod
    def _check_plan_consistency(
        *, entry: UpgradePlanEntry, device: Device, task: UpgradeTask
    ) -> AdapterResult | None:
        """§11.3 五项校验的预检视角（完整判定见 ``planner.consistency``）。

        **V1.25：不再比对版本**（用户口径"删除所有版本对比校验，允许同版本 / 降级刷写"）。
        原先这里与 ``PlanConsistencyCheck.check_current_version`` 各比一次
        "实时版本 vs 计划基线"，任一处变化就判 ``STALE_PLAN``。最典型的误伤是
        **同一张物理卡的多个控制器**：c1 刷完复位会让 c0 的计划基线一起变，
        轮到 c0 时被判"计划过期"（现场 ``JOB-20260930T014344-GERRY-PC-001``）。

        保留的是**身份类**判据（设备存在 + BDF 一致）—— 它们防的是"刷错卡"，
        与版本高低无关；``task`` 参数保留是为了签名稳定（调用方仍传）。
        版本**可解析性**（读不到 / 解不出）仍由 ``_check_version_parsable`` 把关，
        那是"能不能拿到版本事实"，不是"版本高低对比"。
        """
        if entry.pci_address and device.pci_address and entry.pci_address != device.pci_address:
            return AdapterResult.failed(
                ErrorCode.STALE_PLAN,
                f"实时 BDF {device.pci_address} 已偏离计划 {entry.pci_address}",
            )
        return None

    # ---- 回滚固件 ----
    #     @staticmethod
    #     def _check_rollback_artifact(
    #         *, entry: UpgradePlanEntry, task: UpgradeTask
    #     ) -> AdapterResult | None:
    #         """§17.1 回滚固件可得性（**软阻断**：失败仍可 force，但必须留痕）。

    #         注意这里的判定是"**会不会**没有固件"，与 ``run_rollback_preflight``
    #         的"固件**此刻**是否真的可用"不同。plan 阶段已决策出路径，执行前只需确认
    #         "决策结果没有被后续变更推翻"（例如 plan 里本无固件，用户升级前又没补包）。
    #         """
    #         path = entry.rollback_path
    #         if path is RollbackPath.NONE or task.rollback_path is RollbackPath.NONE:
    #             return AdapterResult.not_supported(
    #                 ErrorCode.ROLLBACK_NO_ARTIFACT,
    #                 "本设备无可用回滚固件：升级失败将无法自动回滚，须显式 --force --reason 承担该风险",
    #             )
    #         if path is not RollbackPath.NONE and not entry.rollback_artifact and not task.rollback_artifact:
    #             return AdapterResult.not_supported(
    #                 ErrorCode.ROLLBACK_NO_ARTIFACT,
    #                 f"路径 {path.value} 已选定但未登记固件定位符，无法在失败时取用",
    #             )
    #         return None

    #     def _check_rollback_ammo(self, *, task: UpgradeTask, firmware: FirmwareManifest) -> AdapterResult | None:
    #         """§17.2 固件存在性（硬条件）：路径与定位符齐备，且固件文件确实可得。"""
    #         path = task.rollback_path
    #         if path is RollbackPath.NONE:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 f"{task.task_id} 回滚路径为 NONE，无法执行回滚（须人工介入）",
    #             )
    #         if path is RollbackPath.REPO_IMAGE:
    #             if self._local_rollback_image(firmware) is None:
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                     f"仓库回滚镜像不可得：{firmware.rollback.firmware_file}",
    #                 )
    #         elif path is RollbackPath.DUMPED_IMAGE:
    #             if not task.backup_path:
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                     "转储镜像路径未登记（backup_path 为空），无法取用回滚固件",
    #                 )
    #             if _resolve_dumped_image(task.backup_path) is None:
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                     f"转储镜像不存在于主控备份目录（重启后目标机临时文件不可信）：{task.backup_path}",
    #                 )
    #         return None

    #     @staticmethod
    #     def _check_rollback_version(*, task: UpgradeTask, firmware: FirmwareManifest) -> AdapterResult | None:
    #         """§17.2 核心：``version_compare(rollback_version, original_version) == 0``。

    #         版本不等即**禁止回滚** —— 否则会把设备刷成第三个版本，
    #         这是比"不回滚"严重得多的故障（§10.3 R29）。
    #         """
    #         original = task.original_version
    #         if not original:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 "original_version 快照缺失，无法建立回滚比对基线（禁止在无基线时回滚）",
    #             )
    #         declared = (
    #             task.rollback_version
    #             or (firmware.rollback.version if task.rollback_path is RollbackPath.REPO_IMAGE else None)
    #         )
    #         if task.rollback_path is RollbackPath.BACKUP_BANK:
    # bank 路径的版本由实测决定（下一项检查），此处不预判
    #             return None
    #         if not declared:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 f"回滚固件版本未声明（路径 {task.rollback_path.value}），无法确认回滚目标版本",
    #             )
    #         if version_compare(declared, original).order != 0:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 f"回滚固件版本 {declared} 不等于原始版本 {original}："
    #                 "强行回滚会把设备刷成第三个版本（§10.3 R29）",
    #             )
    #         return None

    #     @staticmethod
    #     def _check_backup_bank_version(*, device: Device, task: UpgradeTask) -> AdapterResult | None:
    #         """§17.2 / §10.3 R29 硬条件：走 bank 路径须**实测** ``backup_bank_version == original_version``。

    #         flash 会同步 backup bank，因此"声明支持双镜像"绝不等于"bank 里还是老版本"。
    #         实测不等即视为该路径不可用 —— 绝不"先切了再说"。
    #         """
    #         if task.rollback_path is not RollbackPath.BACKUP_BANK:
    #             return None
    #         measured = device.backup_bank_version
    #         original = task.original_version or ""
    #         if not measured:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 "无法实测 backup bank 版本（采集失败即视为不可用，禁止盲目切 bank）",
    #             )
    #         if not original:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, "original_version 缺失，无法验证 bank 版本硬条件"
    #             )
    #         if version_compare(measured, original).order != 0:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 f"backup bank 实测版本 {measured} != 原始版本 {original}：切过去得到的是新固件，"
    #                 "构成虚假回滚（§10.3 R29）",
    #             )
    #         return None

    #     def _check_rollback_image_hash(
    #         self, *, task: UpgradeTask, firmware: FirmwareManifest
    #     ) -> AdapterResult | None:
    #         """§18 第 2 条：回滚固件须执行与升级相同的双重 SHA256 校验。"""
    #         from ...hashing import sha256_file

    #         if task.rollback_path is RollbackPath.BACKUP_BANK:
    #             return None  # bank 不涉及镜像文件
    #         if task.rollback_path is RollbackPath.DUMPED_IMAGE:
    #             dumped = _resolve_dumped_image(task.backup_path)
    #             if dumped is None:
    #                 return None  # 缺失已由 _check_rollback_ammo 报出
    #             sidecar = dumped.parent / _RUNNING_FW_SHA_NAME
    #             if not sidecar.is_file():
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                     f"转储镜像缺少哈希凭证（{sidecar.name}），未通过主控复算的转储不得作为固件",
    #                 )
    #             expected = sidecar.read_text(encoding="utf-8").strip().split()[0]
    #             actual = sha256_file(dumped)
    #             if expected.lower() != actual.lower():
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                     f"转储镜像哈希与凭证不符：期望 {expected}，实测 {actual}",
    #                 )
    #             return None
    #         candidate = self._local_rollback_image(firmware)
    #         if candidate is None:
    #             return None  # 缺失已由 _check_rollback_ammo 报出
    #         expected = firmware.rollback.sha256
    #         if not expected:
    #             return None
    #         actual = sha256_file(candidate)
    #         if actual.lower() != expected.lower():
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 f"仓库回滚镜像哈希不符：期望 {expected}，实测 {actual}",
    #             )
    #         return None

    # ---- 资源与状态 ----
    # 上面两段回滚检查停用时，`def` 被整行注释而 `@staticmethod` 留了活着的那份，
    # 于是装饰器一路落到本函数上（两段都落，成了 `staticmethod(staticmethod(fn))`）。
    # 后果不是报错而是**伪装**：`self._check_task_conflict(...)` 抛 TypeError，被
    # :meth:`_safe` 收敛成 "TASK_CONFLICT + 执行异常"，于是**每台设备每次都硬阻断**，
    # 而界面上只写着"本地存在冲突任务"。停用带装饰器的函数必须连装饰器一起注释。
    def _check_task_conflict(
        self, *, host: Host, device: Device, task: UpgradeTask
    ) -> AdapterResult | None:
        """本地 SQLite 冲突检查（跨主控由目标机设备锁兜底，§17.1 / §16.1）。

        ``repository`` 未注入时跳过：预检不应因"没接数据库"而阻断，
        但要明确这是**降级**而非"无冲突" —— 设备锁仍在下一项强制把关。

        **认卡的锚点必须是物理槽位**（``host_id + pci_address``），见
        :meth:`Repository.conflicting_tasks`：预检拿到的是**实时发现**的设备对象
        （名字可能带序列号后缀），而库里 Task 行存的是**计划绑定**的名字；
        只比名字会让同一张卡的冲突"时灵时不灵"。

        **必须排除当前任务自身**：主循环在进入本检查前已把当前 Task 以
        ``PREFLIGHT``（未闭环、属运行态）写库，若不排除，设备会与自己的这条
        任务相冲突，凡是能走到本检查的任务都必然被自己挡成 ``TASK_CONFLICT``。
        按 ``job_id`` + ``task_id`` 联合排除 —— ``task_id``（如 ``TASK-001``）跨 Job
        会重复，只按 ``task_id`` 排除会误伤其他 Job 里真正并发的同设备任务。
        """
        if self._repository is None:
            return None
        try:
            conflicts = self._repository.conflicting_tasks(
                [device.device_id],
                host_id=host.id,
                pci_address=device.pci_address,
            )
        except Exception as exc:
            # 读库失败（SQLite busy / 库被占用 / 迁移中）**不能**当"无冲突"放行：
            # TASK_CONFLICT 是不可 --force 的硬阻断，是主控侧防两个进程/两台机器同时
            # 刷同一张卡的主要保护。读不到就拦，把不确定性交给人工，而不是赌一把。
            from ...logstore.redact import redact

            return AdapterResult.failed(
                ErrorCode.TASK_CONFLICT,
                f"无法核对设备冲突（本地任务库读取失败）：按保守口径阻断 "
                f"{host.id} / {device.pci_address or device.device_id}，"
                "避免与状态未知的并发任务撞同一张卡。"
                "请确认数据库可读写（WAL / busy_timeout）后重试。",
                raw=redact(str(exc)),
            )
        culprits = [
            other
            for other in conflicts
            if other.state not in _TERMINAL_STATES
            and not (other.job_id == task.job_id and other.task_id == task.task_id)
        ]
        if culprits:
            return AdapterResult.failed(
                ErrorCode.TASK_CONFLICT,
                _conflict_note(host=host, device=device, current=task, culprits=culprits),
            )
        return None

    def _check_device_lock(self, *, host: Host, device: Device) -> AdapterResult | None:
        """§16.1 目标机侧设备锁**可获取性**探测（实际获取在 ``DEVICE_LOCK_ACQUIRE`` 阶段）。

        **判据是保守的：只要锁目录存在，就阻断**（``LOCK_HELD``，硬阻断且禁 force）。
        不再按 TTL 把"陈旧锁"当可抢占而放行，理由：

        * 执行期确实会在心跳超 TTL 时抢占，但那是**执行期**用目标机本地时间 + 实际
          探测得到的判断，并带 nonce 回读核对；预检在另一个进程里按同一 TTL 放行，
          等于把"这把锁能不能拿走"拆成两处判定，且预检这一处没有抢占后的归属核对；
        * 主控崩溃留下的残锁由**显式恢复路径**清（§15.1 第 5 条：``job recover`` 只
          回收**本主控自己**的陈旧锁），不该由每个新任务在预检里"顺手"放行 —— 放行的
          代价是两台主控同时刷同一张卡（砖卡，不可逆）。

        锁目录在、但 ``owner.meta`` 读不出（别人刚 ``mkdir`` 还在写 meta，或崩溃残锁）
        同样阻断：那可能是另一位运维正在取锁的毫秒窗口。
        """
        if self._executor is None:
            return None
        from ...paths import remote_device_lock_path

        # 目录形状走全仓唯一实现（与执行期 TaskRunner、恢复扫描逐字相同）——
        # 自己拼一份的后果是锁根一改就"预检说没锁、执行期却拿到陈旧锁"（P1-8）。
        lock_dir = remote_device_lock_path(self._settings.lock.root, host.id, device.device_id)
        meta_path = f"{lock_dir}/{DEVICE_LOCK_META_NAME}"
        # 一条命令同时回答两件事：目录在不在（哨兵）与 meta 能不能读出。
        # ``cat ... || true`` 单独用时分不开"没锁"与"锁在但 meta 读不出" —— 两者处置
        # 相反（前者放行、后者阻断），判据必须写对，否则语义一变就静默退化。
        probe = (
            f"if [ -d {shlex.quote(lock_dir)} ]; then echo __FW_LOCK_DIR_PRESENT__; "
            f"cat {shlex.quote(meta_path)} 2>/dev/null; fi"
        )
        output = _exec_safe(self._executor, probe)
        if "__FW_LOCK_DIR_PRESENT__" not in output:
            return None
        # 哨兵行必须剥掉再解析：``_parse_meta`` 只在文本以 ``{`` 开头时走 JSON 分支，
        # 带着哨兵会把整行 JSON 当 ``key: value`` 行式解析，读出的持有者全是垃圾。
        rest = output.split("__FW_LOCK_DIR_PRESENT__", 1)[1].strip()
        meta = _parse_meta(rest) if rest else {}
        owner = meta.get("owner_host") or meta.get("controller_host", "unknown")
        job_id = meta.get("job_id", "unknown")
        task_id = meta.get("task_id", "unknown")
        state_note = (
            "记录的心跳已超过 lock.ttl，疑似残锁"
            if _lock_is_stale(meta, ttl=self._settings.lock.ttl)
            else "心跳仍在 TTL 内，属活跃持有"
        )
        return AdapterResult.blocked(
            ErrorCode.LOCK_HELD,
            f"设备锁目录已存在（{lock_dir}）：{state_note}；"
            f"持有者 {owner} / Job {job_id} / Task {task_id}。"
            "LOCK_HELD 属硬阻断，--force 不可绕过（§16.1）。"
            "若确认是本主控崩溃留下的残锁，用 `fwmanager job recover` 按 §15.1 第 5 条回收"
            "（只回收本主控自己的陈旧锁）；确认目标机上没有其它主控在刷同一张卡后再重试。",
        )

    @staticmethod
    def _check_array_health(*, device: Device) -> AdapterResult | None:
        """§17.1 设备健康门槛（**V1.25 起降为告警**）：阵列 degraded / rebuilding / BBU 异常。

        用户口径（2026-10-06）："允许降级操作" —— 阵列处于降级 / 重建状态**不再阻断刷写**，
        只留一条告警（`ERROR_CODES[ARRAY_DEGRADED].blocking` 已由 SOFT 改为 WARNING，
        报告与日志里会以「告警：…」出现，`--force ARRAY_DEGRADED` 也随之失效）。

        此处仍以发现的 ``health`` 快照判定，并把 ``detail`` 写清楚（哪张卡、什么状态），
        因为"只记告警"不等于"不说" —— 降级阵列上刷固件是有风险的窗口，
        操作员需要一眼看到自己在什么状态下按了确认。
        """
        if device.health in UNHEALTHY_ARRAY_STATES:
            return AdapterResult.blocked(
                ErrorCode.ARRAY_DEGRADED,
                f"{device.display_label()} 健康状态 {device.health.value}"
                f"（{device.health_detail or '详见发现日志'}）："
                "阵列处于降级 / 重建等风险态，本次仍按告警放行 —— 请确认当前处于可接受的操作窗口",
            )
        return None

    def _check_disk_space(self, *, host: Host) -> AdapterResult | None:
        """§17.1 磁盘空间（**软阻断**）：远端工作目录与 ``/tmp`` 余量下限。

        余量按**主机**缓存在本 Job 的 ``_host_facts``：同一台主机上的 N 张卡原来
        要各跑一次 ``df``（逐任务一次 SSH 往返），而这台机器在这几分钟预检窗口里的
        余量变化不改变"够 / 不够"的结论 —— 第二台起直接用第一台的读数。
        """
        if self._executor is None:
            return None
        facts = self._host_facts.setdefault(host.id, {})
        if "disk_free" in facts:
            free = facts["disk_free"]
        else:
            from ...transport.sftp import SFTPManager

            sftp = SFTPManager(self._executor._ssh, self._settings)
            free = sftp.remote_free_space(self._settings.lock.root.rsplit("/", 1)[0] or "/tmp")
            facts["disk_free"] = free
        if free is None:
            return None  # 采集不到不臆断为不足（软阻断更不该基于缺失数据触发）
        if free < _MIN_FREE_BYTES:
            return AdapterResult.blocked(
                ErrorCode.NO_SPACE,
                f"目标机剩余空间 {free // (1024 * 1024)} MiB 低于下限 "
                f"{_MIN_FREE_BYTES // (1024 * 1024)} MiB",
            )
        return None

    @staticmethod
    def _check_controller_index(*, host: Host, device: Device) -> AdapterResult | None:
        """§17.1 cIndex 重新解析一致（此处仅记录"解析可用"；两次比对在任务执行期）。

        预检阶段无 Adapter 实例（需先建连），故本项在执行期由 ``TaskRunner``
        调用 Adapter 的 ``resolve_controller_index`` 完成两次比对；
        此处返回 ``None`` 表示"由执行期接管"，避免在无连接时伪造通过/失败。
        """
        return None

    @staticmethod
    def _check_tool_exists(adapter) -> AdapterResult | None:
        """厂商工具在目标机上**存在且可用**（§17.1 升级工具存在；**不判版本**）。

        判定本体（不带缓存）；缓存口见 :meth:`_check_tool_exists_cached`。
        """
        detect = getattr(adapter, "detect", None)
        if not callable(detect):
            return None
        return detect()

    def _check_tool_exists_cached(self, *, host: Host, adapter) -> AdapterResult | None:
        """厂商工具在目标机上**存在且可用**（§17.1），带**主机级缓存**。

        判据只有一条：Adapter 的 ``detect()`` 能跑通 —— 它先探"已分发目录里有没有
        这个可执行文件"，再退回 ``PATH``，然后要求 ``-v`` 输出能解析出版本号。
        版本号只用于**记录与日志**，不与 ``manifest.upgrade.min_tool_version`` 比较
        （用户口径 2026-09-30：只要存在、可用即可）。

        为什么值得单独接一条线：``detect()`` 在**发现期**也跑，但发现期失败只让该类型
        "整体跳过"，设备若已在库里（上一轮扫描入库）仍会被排进计划。等到执行期下发
        第一条命令才失败，现场看到的只是厂商工具自己的一句报错，定位成本高得多。

        **缓存只收成功结论**（同主机同工具整个执行期只探一次）：工具一旦分发就不会
        在执行中途消失，成功是稳定的；而**失败**未必 —— 同主机前一张卡 Upload 还没
        跑过、工具尚未分发，后一张卡时可能已经分发好了。把失败也缓存会让好卡被
        上一张卡的旧结论连坐，所以失败一律逐卡重探（行为与从前逐字一致）。

        ``adapter`` 为 ``None``（无 Adapter 的执行路径）时返回 ``None`` = 不判定，
        与 ``_check_controller_index`` 的"由执行期接管"同一处理方式 ——
        预检不该在拿不到证据时伪造一个通过或失败。
        """
        detect = getattr(adapter, "detect", None)
        if not callable(detect):
            return None
        key = f"tool::{getattr(adapter, 'name', '')}::{getattr(adapter, 'tool_binary', '')}"
        cached = self._host_facts.setdefault(host.id, {}).get(key)
        if cached is not None:
            return cached
        result = detect()
        if result is not None and result.status is AdapterStatus.SUCCESS:
            # FrozenSchemaModel 是不可变的：缓存它不会让并发任务看到半截对象。
            self._host_facts[host.id][key] = result
        return result

    def _check_cold_boot_channel(
        self, *, host: Host, entry: UpgradePlanEntry
    ) -> AdapterResult | None:
        """§17.1：需要断电冷启动的设备，执行前必须存在**一条能用的冷启动通道**。

        为什么必须有这一条（2026-10-19，JOB-20261019T075812）：冷启动是刷写后**唯一**
        的激活动作，而它是全仓唯一的主控→BMC 写操作。两条通道（主控带外 pyghmi /
        被控机本地 ipmitool KCS）都不可用时，命令根本发不出去 —— 现场表现却是
        刷写"成功"、设备停在旧固件上、任务落 HOST_UNREACHABLE（完整因果见
        core/oob_power.py 与 runner._issue_power_cycle_via_kcs 的注释）。
        把这件事判定在**刷写前**，代价是零；放到刷写后，就是"卡已写入、只能人工进机房"。

        判定顺序与执行期一致：先试主控带外（只读 Get Chassis Status，不发写请求），
        再探被控机本地 ipmitool。只读探测**不越界**：冷启动的写边界仍在 issue_power_cycle。

        只对 entry.power_cycle_after_upgrade 为真的设备判定；其余设备返回 None（不判定），
        不给不需要冷启动的机器凭空加一道门禁。
        """
        if not getattr(entry, "power_cycle_after_upgrade", False):
            return None
        # AC 完全掉电（2026-10-23）：平台**不下发**任何命令，这条门禁没有对象 ——
        # 它存在的意义是"命令发不出去就刷前阻断"，而 AC 本来就不发命令。
        if getattr(entry, "ac_power_cycle_after_upgrade", False):
            return None
        # 没有目标机执行通道的调用路径（单测 / 特殊装配）：不判定，避免误伤。
        if self._executor is None:
            return None

        from ..activation import HOST_IPMITOOL_PROBE
        from ..oob_power import probe_power_state

        username, password = host.bmc_login()
        oob = probe_power_state(bmc_address=host.bmc_address, username=username, password=password)
        if not oob.ok and oob.resend_safe:
            # 只读探测：连会话都没建起来时重试一次**无任何副作用**，能挡住 BMC 偶发
            # 慢响应（2026-10-19 现场那台 BMC 一次读就花了 30.2s）。
            oob = probe_power_state(
                bmc_address=host.bmc_address, username=username, password=password
            )
        if oob.ok:
            return None

        # 带外不通 → 看被控机本地 KCS。探测命令与执行期 _issue_power_cycle_via_kcs
        # 逐字同源（HOST_IPMITOOL_PROBE + 同一 sudo 前缀），否则"预检说能用、执行期
        # 说没装"又是两套判据（P1-8 那类漂移）。
        prefix = ""
        get_prefix = getattr(getattr(self._executor, "_ssh", None), "privilege_prefix", None)
        if callable(get_prefix):
            prefix = str(get_prefix() or "")
        if _exec_safe(self._executor, f"{prefix}{HOST_IPMITOOL_PROBE}"):
            return None

        return AdapterResult.failed(
            ErrorCode.COLD_BOOT_CHANNEL_UNAVAILABLE,
            (
                f"计划声明本设备刷后需断电冷启动，但两条通道都不可用，冷启动指令注定"
                f"下发不出去（{oob.reason}）；被控机 {host.id} 上 {HOST_IPMITOOL_PROBE} "
                f"也没有命中。请修好 BMC 地址/凭据/网络，或为被控机安装 ipmitool，"
                f"然后重跑预检 —— 此处是刷写前阻断，设备尚未被写入。"
            ),
        )

    @staticmethod
    def _check_product_command(adapter, product) -> AdapterResult | None:
        """未登记产品表的 ``upgrade_command``、且**实现已被判断会绕过覆盖** → 硬阻断。

        这是本仓库反复出现的一类缺陷的现场护栏：产品表给某型号写了命令，却有一条
        下发点没走 :meth:`~firmware_manager.adapters.base.DeviceAdapter.flash_command_template`
        —— 表里改了 ``activate`` → ``ResetNow``，升级路径生效、另一处重刷照旧跑旧命令，
        而两边日志都写着"命令已下发"，事后完全查不出来。

        与 :func:`ProductCatalog.validate_upgrade_commands` 的分工：

        * 那里在**界面选择时**校验，只认静态的"首 token 是不是本行 ``tool``"，
          没有 Adapter 实例，因而给不出"实现真会用吗"的结论；
        * 这里在**预检期**拿到了真正要执行的那一个 Adapter，跑的是源码扫描
          （:meth:`~firmware_manager.adapters.base.DeviceAdapter.audit_unoverridden_writes`），
          能看见厂商工具探测的结果，也就能在 flash 窗口打开**之前**拦下来。

        判据是窄的：**只**在"产品表确实给了命令"（否则绕不绕过与表无关）且
        实现自审报出问题时阻断。自审拿不到源码、或 Adapter 没有这个方法，
        一律放行 —— 护栏不该因为自己出错而拦住刷写。
        """
        command = str(getattr(product, "upgrade_command", "") or "").strip()
        if not command:
            return None
        audit = getattr(adapter, "audit_unoverridden_writes", None)
        if audit is None:
            return None
        try:
            problems = tuple(audit())
        except Exception:
            return None
        if not problems:
            return None
        return AdapterResult.blocked(
            ErrorCode.PRODUCT_COMMAND_DRIFT,
            f"产品表为 {getattr(product, 'label', '')} 登记了 upgrade_command"
            f"（{command}），但实现里有下发点绕过了它：{'；'.join(problems)}。"
            "现在刷下去的命令会与产品表不一致，已阻断（请修正 Adapter 或清空该字段）。",
        )

    def _collect_reboot_facts(self, *, host: Host, device: Device) -> dict[str, bool]:
        """§17.3 第 3 条：会话 / 挂载 / 多路径采集（无执行器时保守返回空 —— 不臆断为有业务）。"""
        if self._executor is None:
            return {}
        # ``grep -c`` 无匹配时**先打印 0、再以退出码 1 结束**，于是 ``|| echo 0`` 会再补
        # 一个 0：``MOUNT``/``MULTIPATH`` 各占两行，整句统计在日志里被拆成三行
        # （2026-10-16 现场日志正是如此）。兜底改成"为空才补 0"，命令恒定只吐一行。
        script = (
            "s=$(who 2>/dev/null | wc -l); "
            "m=$(grep -cE '^[^#].* (nfs|nfs4|cifs|iscsi|fuse\\.)' /proc/mounts 2>/dev/null); "
            "p=$(ls /dev/mapper 2>/dev/null | grep -c multipath); "
            "m=${m:-0}; p=${p:-0}; "
            'echo "SESSION=${s:-0} MOUNT=${m:-0} MULTIPATH=${p:-0}"'
        )
        output = _exec_safe(self._executor, script)
        if not output:
            return {}
        fields = dict(token.split("=", 1) for token in output.split() if "=" in token)
        return {
            "active_sessions": _positive_int(fields.get("SESSION")),
            "active_mounts": _positive_int(fields.get("MOUNT")),
            "multipath_active": _positive_int(fields.get("MULTIPATH")),
        }


# ======================================================================
# 内部辅助（模块级，便于单测直接覆盖边界）
# ======================================================================

#: 目录键安全字符集（与 :data:`~firmware_manager.constants.PATH_SAFE_ID_PATTERN` 同源）。
_PATH_SAFE_RE: Final[re.Pattern[str]] = re.compile(PATH_SAFE_ID_PATTERN)

#: 远端工作目录余量下限（100 MiB）：固件镜像通常数十 MB，留出解包与日志空间。
_MIN_FREE_BYTES: int = 100 * 1024 * 1024

#: 转储镜像的哈希凭证文件名（与 ``Layout.running_fw_sha256_name`` 同源常量）。
_RUNNING_FW_SHA_NAME: Final[str] = BACKUP_FILE_RUNNING_FW_SHA256

_TERMINAL_STATES: frozenset[TaskFsmState] = frozenset(
    {
        TaskFsmState.SUCCESS,
        TaskFsmState.FAILED,
        TaskFsmState.ABORTED,
        TaskFsmState.BLOCKED,
        TaskFsmState.NO_MATCH,
        TaskFsmState.UNSUPPORTED,
        TaskFsmState.STALE_PLAN,
        TaskFsmState.DEVICE_LOST,
        TaskFsmState.HOST_UNREACHABLE,
        TaskFsmState.ROLLBACK_SUCCESS,
        TaskFsmState.ROLLBACK_FAILED,
        TaskFsmState.CANCELLED,
        TaskFsmState.FAILED_CONNECT,
        TaskFsmState.FAILED_DISCOVERY,
    }
)

_ITEMS_BY_NAME: dict[str, PreflightItem] = {item.name: item for item in PREFLIGHT_ITEMS}


#: 保留的历史检查项映射（回滚预检已停用，仍保留供旧计划 / 报告解析）。
#: 错误码取自 §19.3；除 ``ROLLBACK_NO_ARTIFACT``（软，事前告警）外，
#: 这些项的失败一律以 ``ROLLBACK_PRECHECK_FAILED`` 归因。
_ROLLBACK_ONLY_CODES: dict[str, ErrorCode] = {
    "rollback_version": ErrorCode.ROLLBACK_PRECHECK_FAILED,
    "rollback_bank_version": ErrorCode.ROLLBACK_PRECHECK_FAILED,
    "rollback_precheck_timeout": ErrorCode.ROLLBACK_PRECHECK_FAILED,
}


class _Fn:
    """把闭包包装成 :class:`PreflightCheck`（避免为每个检查项定义一个类）。"""

    __slots__ = ("item", "_fn")

    def __init__(self, name: str, fn: object, *, code: ErrorCode | None = None) -> None:
        declared = _ITEMS_BY_NAME.get(name)
        if declared is None:
            fallback = code or _ROLLBACK_ONLY_CODES.get(name, ErrorCode.ROLLBACK_PRECHECK_FAILED)
            declared = _item(name, fallback)
        self.item = declared
        self._fn = fn

    def run(self) -> AdapterResult | None:
        return self._fn()  # type: ignore[operator]


def _item(name: str, code: ErrorCode, detail: str = "") -> PreflightItem:
    """构造清单项：**分级一律以 §19.3 字典为唯一真相**。

    为什么不信 :data:`PREFLIGHT_ITEMS` 里写的级别：那张表是"检查项 → 主错误码"的
    声明式镜像，一个检查项可能上报多个错误码（如 ``pci_identity`` 既可报
    ``PCI_ID_MISMATCH`` 也可报 ``AMBIGUOUS_FIRMWARE_MATCH``），而每个错误码的
    硬/软分级在 §19.3 里已逐条定义。若以表里的级别为准，就会出现
    "同一个 ``VERSION_CANONICAL_MISMATCH`` 在 A 项算硬、在 B 项算警告"的口径分叉。

    仅在字典**查不到**该码时（不应发生）才回退到表里声明的分级。
    表里的 ``name`` 仍用于报告输出与 pytest 定位，故保留。

    ``detail`` 在此统一限长（见 :func:`_clip_detail`）：它是检查函数给的现场明细，
    长度由各个 ``_check_*`` 自由发挥，而报告文案有上限 —— 收拢在一个出口削峰，
    比要求每个检查函数自己控长可靠。
    """
    spec = ERROR_CODES.get(code)
    declared = _ITEMS_BY_NAME.get(name)
    if spec is not None:
        return PreflightItem(
            name=name, error_code=code, blocking=spec.blocking, detail=_clip_detail(detail)
        )
    return PreflightItem(
        name=name,
        error_code=code,
        blocking=declared.blocking if declared is not None else BlockingLevel.HARD,
        detail=_clip_detail(detail),
    )


def _item_for(name: str, code: ErrorCode | None, detail: str = "") -> PreflightItem | None:
    if code is None:
        return None
    return _item(name, code, detail=detail)


#: 单项明细的上限（足够写清"哪条 Task、什么状态、下一步跑哪条命令"）。
_DETAIL_MAX_CHARS = 400
#: :meth:`PreflightReport.describe` 的总长上限（它会进 ``task.error_message``、
#: 界面闭环行与 ``job.log`` 的单行）。
_DESCRIBE_MAX_CHARS = 1600


def _clip_detail(text: str) -> str:
    """明细限长（去多余空白）；空串原样返回，以便 ``describe()`` 退回只有错误码。"""
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return ""
    return cleaned if len(cleaned) <= _DETAIL_MAX_CHARS else f"{cleaned[:_DETAIL_MAX_CHARS]}…"


def _merge_detail(left: str, right: str) -> str:
    """同一错误码多条明细合并（去重、限长）—— 保留哪一条都不如两条都在。"""
    if not left:
        return right
    if not right or left == right:
        return left
    return _clip_detail(f"{left}；{right}")


def _render_item(item: PreflightItem) -> str:
    """错误码 + 现场明细（无明细时退回只有错误码，与从前一致）。"""
    return f"{item.error_code.value}（{item.detail}）" if item.detail else item.error_code.value


def _conflict_note(
    *, host: Host, device: Device, current: UpgradeTask, culprits: list[UpgradeTask]
) -> str:
    """未闭环 Task 的完整文案（报告/界面共用这一个出口）。

    为什么要把 Job ID / Task ID / 状态都拼上：``TASK_CONFLICT`` 只说"本地有冲突
    任务"，而解开它需要的恰恰是**哪一条** —— 库里那条残 Task 的当前状态决定
    它能怎么闭环（未越界可 ``ABORTED``，已越过 ``FLASH_BOUNDARY`` 只能收 ``FAILED``
    / ``HOST_UNREACHABLE`` 这类"待人工核对"终态，§14 约束 5）。
    不写出口则次次都要人去翻事件表。
    """
    slot = device.pci_address or device.device_id or "—"
    listed = "；".join(
        f"{item.job_id}/{item.task_id}（设备 {item.device_id}，状态 {item.state.value}，"
        f"{'已越过 FLASH_BOUNDARY，卡已被写过' if item.flash_boundary_crossed else '未越界'}）"
        for item in culprits[:3]
    )
    more = f"；另有 {len(culprits) - 3} 条" if len(culprits) > 3 else ""
    return (
        f"主机 {host.id} 槽位 {slot} 上有 {len(culprits)} 条未闭环 Task：{listed}{more}。"
        f"当前任务 {current.job_id}/{current.task_id} 不与之冲突。"
        "这些残迹通常是主控进程执行中途退出或断电留下的，不会自愈；"
        "闭环出口：界面启动时的『未闭环任务』提示，或命令 `fwmanager job orphans --apply`（§15.2）。"
    )


def _strictest(left: BlockingLevel, right: BlockingLevel) -> BlockingLevel:
    """取更严的一档（同一错误码被多处上报时，宁可拦得住也不放过）。"""
    return left if BLOCKING_LEVEL_RANK[left] <= BLOCKING_LEVEL_RANK[right] else right


def _dedupe(items: Iterable[PreflightItem]) -> list[PreflightItem]:
    """同一错误码只报一次（保留首次出现的顺序，取最严分级，**合并明细**）。

    丢明细等于丢现场：两条不同检查报同一错误码时，只留一条会让另一条的原因
    从报告里消失；而两个 ``detail`` 都拼上才能回答"到底哪里不符"。
    """
    seen: dict[ErrorCode, PreflightItem] = {}
    for item in items:
        current = seen.get(item.error_code)
        if current is None:
            seen[item.error_code] = item
            continue
        seen[item.error_code] = PreflightItem(
            name=current.name,
            error_code=item.error_code,
            blocking=_strictest(current.blocking, item.blocking),
            detail=_merge_detail(current.detail, item.detail),
        )
    return list(seen.values())


def _resolve_dumped_image(backup_path: str | None) -> Path | None:
    """定位主控侧转储镜像：``backup_path`` 可为目录或文件路径（§12）。

    默认文件名取 :data:`~firmware_manager.constants.BACKUP_FILE_RUNNING_FW`，
    与 ``BackupManager`` 落盘名保持一致 —— 两侧各拼一个名字是典型的漂移源。
    """
    if not backup_path:
        return None
    path = Path(backup_path)
    if path.is_file():
        return path
    if path.is_dir():
        candidate = path / BACKUP_FILE_RUNNING_FW
        return candidate if candidate.is_file() else None
    return None


def _safe(value: str) -> str:
    """目录键安全化（与 :func:`~firmware_manager.identity.assert_path_safe` 同口径）。

    这里用宽松版本：探测锁存在性时，非法键直接返回一个**绝不会匹配**的占位串，
    而不是抛异常 —— 键非法应在更早的模型校验处失败，预检不该因它整批中断。
    """
    return value if _PATH_SAFE_RE.match(value or "") else "__invalid__"


def _exec_safe(executor: RemoteExecutor, command: str) -> str:
    """执行只读探测命令；失败返回空串（预检探测不得因通道问题炸掉）。"""
    try:
        result = executor.run(command, timeout=30)
    except Exception:
        return ""
    if result.error_code is not None or result.timed_out:
        return ""
    return result.stdout.strip()


def _parse_meta(text: str) -> dict[str, str]:
    """解析 ``owner.meta``（``key: value`` 行式，兼容 JSON 片段）。"""
    meta: dict[str, str] = {}
    stripped = text.strip()
    if stripped.startswith("{"):
        import json

        try:
            loaded = json.loads(stripped)
        except ValueError:
            loaded = {}
        if isinstance(loaded, dict):
            return {str(k): str(v) for k, v in loaded.items()}
        return {}
    for line in stripped.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    return meta


def _lock_is_stale(meta: dict[str, str], *, ttl: int) -> bool:
    """心跳超 TTL 即陈旧锁（可抢占）；时间戳不可解析时保守判为**活跃**。

    保守方向的选择理由：误判"陈旧"会导致两主控同时刷同一张卡（砖卡，不可逆）；
    误判"活跃"只是让运维多等一个 TTL 周期或人工清理。
    """
    from datetime import datetime, timezone

    stamp = meta.get("heartbeat_at") or meta.get("acquired_at")
    if not stamp:
        return False
    text = stamp.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    age = (datetime.now(tz=timezone.utc) - parsed).total_seconds()
    return age > ttl


def _shares_out_of_band_port(*, host: Host, device: Device) -> bool:
    """SSH 通道与目标 NIC 是否同一物理口（§17.3 第 2 条）。

    判据：设备的 ``metadata`` 中声明了 ``uplink_interface`` / ``management_port``，
    且与主机 SSH 所用接口一致 → 重启会切断平台自身的接入通道。
    采集不到时**不**报此项（该因子需证据支撑，无证据的 high 风险会引发告警疲劳）。
    """
    ssh_iface = (device.metadata or {}).get("ssh_interface", "")
    oob_iface = (device.metadata or {}).get("uplink_interface", "")
    if ssh_iface and oob_iface and ssh_iface == oob_iface:
        return True
    declared = (device.metadata or {}).get("shares_oob_with_ssh", "").lower()
    return declared in {"1", "true", "yes"}


def _positive_int(value: str | None) -> bool:
    try:
        return int(value or "0") > 0
    except ValueError:
        return False


def _norm(value: str | None) -> str:
    """归一：去空白 + 小写。BDF 与 serial 的比较都大小写不敏感。

    与 ``core/planner/consistency.py:_norm`` 同一口径 —— 两处比的是同一批字段，
    口径分叉会让"计划校验放行、预检拦下"这种自相矛盾的结论出现。
    """
    return (value or "").strip().lower()
