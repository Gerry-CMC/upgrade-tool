"""``VerifyEngine`` —— 升级验证（PRD §2.5 / §12 / §14）。

**为什么必须有验证这一层（§2.5）**：``upgrade command return code = 0`` 只说明"命令执行完了"，
不说明"固件真的换了"。厂商工具可能因为设备忙、镜像与硬件不匹配、bank 切换未生效等原因
返回 0 却什么都没做；也可能返回非 0 但实际已经刷进去了。因此**唯一可信的成功判据**是
"重新 Discovery 读到的实际版本"，返回码只用于**失败诊断**。

三重判据（任一不过即升级失败）：

1. **版本**：重新 Discovery 读 ``firmware_version``，与 ``target_version`` 比对；
2. **健康**：设备 ``health`` 不得比升级前更差（新增非 ``OPTIMAL`` 即判失败）；
3. **配置**：与备份的 ``config.txt`` 拓扑比对（``CONFIG_DRIFT``）。

"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable

    from ...adapters.base import DeviceAdapter

from ...config import Settings
from ...constants import Activation, Component, ErrorCode, HealthStatus
from ...core.backup.manager import BackupSet, _extract_topology
from ...core.models.adapter_result import AdapterResult
from ...core.models.device import Device
from ...core.models.host import Host
from ...core.models.manifest import FirmwareManifest
from ...core.models.task import UpgradeTask
from ...errors import FwManagerError
from ...transport.liveness import LivenessProber
from ...versioning import canonical_version, version_compare
from ..activation import POWER_CYCLE_COMMAND

__all__ = ["VerifyEngine", "VerifyVerdict", "compare_topology"]

#: §12 拓扑维度标签（与 ``_extract_topology`` 返回元组逐位对应）。
_TOPOLOGY_LABELS: Final[tuple[str, ...]] = (
    "VD 数量",
    "VD RAID level",
    "PD 数量",
    "PD 位置",
    "控制器状态",
)

#: 冷启动声明的**可照敲命令**（§29「一跳信息」）。
#:
#: 平台会自己下发断电冷启动（2026-10-14 起由**主控机带外**下发，唯一实现见
#: core/oob_power.py；2026-10-16 起主控侧默认传输是纯 Python 的 pyghmi，ipmitool
#: 兜底），所以"请断电冷启动"这句话对现场是不够的 —— 他得自己去查命令语法。
#: 命令原样给到人手里，这一步才真的是一跳信息（用户 2026-10-13 的口径）。
#:
#: 走到这句提示说明那次下发没生效、或者压根没选重启 —— 现场手动那一步仍是最后手段。
_POWER_CYCLE_NOTE: Final[str] = (
    f"请在 BMC 上执行断电冷启动：{POWER_CYCLE_COMMAND}"
    "（若第 2 步选过「重启」，平台本应已由主控机带外下发过一次 chassis power cycle；"
    "走到这里说明那次没生效，或没有选重启 —— 这一步必须由现场做）"
)

#: **AC 完全掉电**声明的处置口径（2026-10-23）。
#:
#: 与 :data:`_POWER_CYCLE_NOTE` 的关键差别：这一种平台**不下发任何命令**（连
#: ``chassis power cycle`` 都不发），所以不能给现场一条"照敲"的带外命令 ——
#: 必须明说"这一步只能由现场拔电"，否则现场会以为工具会自己发、坐着等。
_AC_POWER_OFF_NOTE: Final[str] = (
    "请对主机执行 AC 完全掉电后重新校验：拔掉/切断**全部** AC 电源输入，"
    "机内（含 BMC 待机供电）彻底失电后再上电。"
    "平台对这种方式**不下发任何重启/冷启动命令** —— 这一步必须由现场做。"
)

#: 健康度由差到好（数值越大越好）；升级后只允许持平或变好。
#: 取值覆盖 :class:`~firmware_manager.constants.HealthStatus` 全部成员。
_HEALTH_RANK: Final[dict[HealthStatus, int]] = {
    HealthStatus.UNKNOWN: -1,
    HealthStatus.FAILED: 0,
    HealthStatus.DEGRADED: 1,
    HealthStatus.REBUILDING: 2,
    HealthStatus.OPTIMAL: 3,
}

#: 明确的"坏"健康度：出现在升级后即判失败（与升级前基线无关）。
#:
#: ⚠️ **V1.25（2026-10-06）：``DEGRADED`` 已移出** —— 用户口径"允许降级操作"，
#: 阵列降级不再阻断刷写（`ARRAY_DEGRADED` 已由 SOFT 降为 WARNING）。若这里仍判失败，
#: "在降级阵列上成功刷完"会以 ``VERIFY_VERSION_MISMATCH`` 收场 —— 一个把成功说成失败、
#: 且错误码指向错误方向的假失败。降级状态仍会出现在验证通过的 message 与 payload 里
#: （`健康度 Degraded`），只是不再决定成败。
#: ``FAILED`` 保留：刷完立刻读到"控制器 Failed"是另一回事 —— 那是刷坏了的强信号。
_BAD_HEALTH: Final[frozenset[HealthStatus]] = frozenset({HealthStatus.FAILED})


@dataclass(frozen=True, slots=True)
class VerifyVerdict:
    """三重判据的逐项结论（任一不过即失败，错误码取 §19.3）。"""

    version_ok: bool
    health_ok: bool
    config_ok: bool
    actual_version: str | None = None
    error_code: ErrorCode | None = None

    @property
    def passed(self) -> bool:
        return self.version_ok and self.health_ok and self.config_ok

    def failure_detail(self) -> str:
        """逐项列出未过的判据（供日志与报告，避免只看到一句"验证失败"）。"""
        failed: list[str] = []
        if not self.version_ok:
            failed.append(f"版本（实测 {self.actual_version or '未知'}）")
        if not self.health_ok:
            failed.append("健康度")
        if not self.config_ok:
            failed.append("配置拓扑")
        return "；".join(failed) if failed else "全部通过"


def actual_version_of(device: Device, *, component: Component = Component.FIRMWARE) -> str | None:
    """设备上某个组件的**实测版本** —— 薄封装，口径唯一归属 :meth:`Device.version_of`。

    保留这个模块级函数是为了让调用点读起来是"取版本"而不是"问设备"；真正的字段映射
    （CPLD → ``cpld_version``、固件 → ``firmware_version``）只有一处实现。
    """
    return device.version_of(component)


class VerifyEngine:
    def __init__(
        self,
        *,
        settings: Settings,
        liveness: LivenessProber | None = None,
        adapter_factory: Callable[[UpgradeTask], DeviceAdapter] | None = None,
    ) -> None:
        self._settings = settings
        self._liveness = liveness
        #: 现场配置读取需要 Adapter（``read_config_snapshot``）；未注入则跳过配置比对。
        self._adapter_factory = adapter_factory

    # ================================================================== #
    # 升级验证
    # ================================================================== #
    def verify_upgrade(
        self,
        *,
        host: Host,
        task: UpgradeTask,
        device: Device,
        firmware: FirmwareManifest,
        backup: BackupSet,
    ) -> AdapterResult:
        """**必须重新 Discovery** 读实际版本（不信任刷写命令返回码）。

        版本未达目标 → ``VERIFY_VERSION_MISMATCH``；配置漂移 → ``CONFIG_DRIFT``。

        调用方传入的 ``device`` 必须是**重新 Discovery 后**的实例（§2.5 第 2 条）。
        本方法自身不重新发现，是为了让"何时重发现"由执行器统一控制
        （重发现可能触发 PCI rescan，不能在验证里隐式做）。

        错误码优先级：**版本不符优先于配置漂移**。若版本压根没变，配置漂移只是
        "设备状态异常"的副产品；先报 ``VERIFY_VERSION_MISMATCH`` 才能让上层的处置
        判定拿到正确的触发原因（两者都会 ``rollback_trigger``，但报告分类与人工处置不同）。
        """
        expected = task.target_version or firmware.firmware_version
        if not expected:
            msg = (
                f"{task.task_id}: 缺少 target_version（Task 与 Manifest 均未提供），"
                "无法验证升级结果——这属计划期缺陷，不得放行"
            )
            raise FwManagerError(msg)

        actual = self._actual_version(device, component=firmware.component)
        version_verdict = self.compare_version(actual=actual, expected=expected)
        health_ok = self._health_not_worse(device, task)
        config_verdict = self._compare_configuration(
            host=host, task=task, backup=backup, device=device
        )
        config_ok = config_verdict.is_success

        verdict = VerifyVerdict(
            version_ok=version_verdict.version_ok,
            health_ok=health_ok,
            config_ok=config_ok,
            actual_version=actual,
            error_code=(
                version_verdict.error_code
                if not version_verdict.version_ok
                else (config_verdict.error_code if not config_ok else None)
            ),
        )
        if verdict.passed:
            return AdapterResult.ok(
                message=f"升级验证通过：实测版本 {actual}（目标 {expected}），健康度 {device.health.value}",
                payload={
                    "actual_version": actual,
                    "expected_version": expected,
                    "health": device.health.value,
                },
            )

        if not verdict.version_ok:
            message = (
                f"升级验证失败：{verdict.failure_detail()}；"
                f"实测 {actual or '未知'} ≠ 目标 {expected}（返回码不作为成功判据，§2.5）"
            )
            # 只有"版本这一项没过"时才谈得上"是不是预期未激活"：健康度坏了 /
            # 拓扑漂了都是独立结论，用激活提示盖上去会把真问题说小。
            note = self._pending_activation_note(
                task=task, firmware=firmware, verdict=verdict, actual=actual
            )
            if note:
                message = f"{message}；{note}"
            return AdapterResult.failed(
                verdict.error_code or ErrorCode.VERIFY_VERSION_MISMATCH,
                message,
                raw=config_verdict.raw,
            )
        if not verdict.health_ok:
            return AdapterResult.failed(
                ErrorCode.VERIFY_VERSION_MISMATCH,
                (
                    f"升级验证失败：版本已达 {actual}，但设备健康度由 "
                    f"{task.current_version or '升级前'} 退化为 {device.health.value}"
                ),
            )
        return AdapterResult.failed(
            config_verdict.error_code or ErrorCode.CONFIG_DRIFT,
            f"升级验证失败：{verdict.failure_detail()}；{config_verdict.message}",
            raw=config_verdict.raw,
        )

    # ================================================================== #
    # 回滚验证
    # ================================================================== #
    #     def verify_rollback(
    #         self,
    #         *,
    #         host: Host,
    #         task: UpgradeTask,
    #         device: Device,
    #         firmware: FirmwareManifest,
    #         backup: BackupSet,
    #     ) -> AdapterResult:
    #         """双条件：``== original_version`` **且** ``!= target_version``，外加配置比对（§10.3）。

    #         ``original_version`` 为空时**拒判**：没有回滚基线就无法证明"回到了原状态"，
    #         此时任何"看起来像成功"的结果都可能是虚假回滚（§10.3 的整条防护链
    #         都建立在 original 可比之上）。
    #         """
    #         original = task.original_version
    #         target = task.target_version or firmware.firmware_version
    #         if not original or not target:
    #             msg = (
    #                 f"{task.task_id}: 回滚验证缺少基线（original={original!r}, target={target!r}），"
    #                 "无法执行双条件判定，拒绝给出结论（§10.3 虚假回滚防护）"
    #             )
    #             raise FwManagerError(msg)

    #         actual = self._actual_version(device)
    #         if actual is None:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 "回滚验证失败：无法读取实际固件版本（重新 Discovery 未取得 firmware_version）",
    #             )

    #         left = version_compare(actual, original)
    #         right = version_compare(actual, target)
    #         if not left.ok or not right.ok:
    #             return AdapterResult.failed(
    #                 ErrorCode.VERSION_UNPARSABLE,
    #                 (
    #                     f"回滚验证失败：版本串不可解析（actual={actual!r}, original={original!r}, "
    #                     f"target={target!r}），禁止猜测判定（§2.3 第 5 条 fail-closed）"
    #                 ),
    #             )
    #         if left.order != 0:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 (
    #                     f"回滚验证失败：实测 {actual} ≠ 原版本 {original}"
    #                     f"（规范化为 {self._canonical_safe(actual)} vs {self._canonical_safe(original)}），"
    #                     "未恢复到升级前状态"
    #                 ),
    #             )
    #         if right.order == 0:
    # 双条件里最容易被忽略的一条：版本"回到了原版本"却仍等于目标版本
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 (
    #                     f"回滚验证失败（虚假回滚）：实测 {actual} 同时等于原版本 {original} 与目标版本 {target}，"
    #                     "判定不一致，禁止计为回滚成功（§10.3）"
    #                 ),
    #             )

    #         config_verdict = self._compare_configuration(host=host, task=task, backup=backup, device=device)
    #         if not config_verdict.is_success:
    #             return AdapterResult.failed(
    #                 config_verdict.error_code or ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 (
    #                     f"回滚后配置未恢复：{config_verdict.message}"
    #                     "（版本已回到原版本但配置拓扑仍与备份不符，判 ROLLBACK_FAILED）"
    #                 ),
    #                 raw=config_verdict.raw,
    #             )
    #         return AdapterResult.ok(
    #             message=(
    #                 f"回滚验证通过：实测 {actual} == 原版本 {original} 且 ≠ 目标版本 {target}；配置拓扑一致"
    #             ),
    #             payload={"actual_version": actual, "original_version": original, "target_version": target},
    #         )

    # ================================================================== #
    # 判据
    # ================================================================== #
    def compare_version(self, *, actual: str | None, expected: str) -> VerifyVerdict:
        """用 :func:`~firmware_manager.versioning.version_compare`；不可解析 → ``VERSION_UNPARSABLE``。

        **不可解析一律判失败并给出 ``VERSION_UNPARSABLE``**，不做任何"字符串相等就算了"
        的降级——那正是 §2.3 明令禁止的退化路径（``24.9.5 > 24.10.1`` 类误判的根源）。
        ``actual`` 为 ``None``（未读到）同样判失败：读不到版本 ≠ 版本正确。
        """
        if actual is None or not str(actual).strip():
            return VerifyVerdict(
                version_ok=False,
                health_ok=True,
                config_ok=True,
                actual_version=actual,
                error_code=ErrorCode.VERIFY_VERSION_MISMATCH,
            )
        result = version_compare(actual, expected)
        if not result.ok:
            return VerifyVerdict(
                version_ok=False,
                health_ok=True,
                config_ok=True,
                actual_version=actual,
                error_code=ErrorCode.VERSION_UNPARSABLE,
            )
        return VerifyVerdict(
            version_ok=result.order == 0,
            health_ok=True,
            config_ok=True,
            actual_version=actual,
            error_code=None if result.order == 0 else ErrorCode.VERIFY_VERSION_MISMATCH,
        )

    #     def rollback_double_condition(self, *, actual: str, original: str, target: str) -> bool:
    #         """虚假回滚检测：切了 bank 但版本没变（``actual == target``）一律判失败。

    #         双条件即 ``== original`` **且** ``!= target``。注意这里**不是**
    #         "``== original`` 或 ``!= target``"：两者必须同时成立。

    #         第三个边界情形：``original`` 与 ``target`` 本身版本相等（**重刷同一版本**）。
    #         自 V1.14 起这是被允许的正常操作（典型场景：上次刷完没重启激活，这次带重启再刷
    #         一遍），但两条件此时互斥、永远不可能同时满足 —— 故返回 ``False``，让上层报
    #         ``ROLLBACK_VERIFY_MISMATCH``。这不是判失败的理由，而是"**版本号无法证明回滚是否
    #         生效**"：设备停在目标版本上，既可能是回滚成功（它本来就是原版本），也可能是
    #         回滚压根没执行。交给人看一眼比机器猜一个结论安全。
    #         """
    #         if version_compare(original, target).order == 0:
    #             return False
    #         left = version_compare(actual, original)
    #         right = version_compare(actual, target)
    #         if not left.ok or not right.ok:
    #             return False
    #         return left.order == 0 and right.order != 0

    # ================================================================== #
    # 内部
    # ================================================================== #
    @staticmethod
    def _pending_activation_note(
        *,
        task: UpgradeTask,
        firmware: FirmwareManifest,
        verdict: VerifyVerdict,
        actual: str | None,
    ) -> str | None:
        """「已刷写但按声明不会立刻生效」的归因提示 —— **只加一句话，不改结论**。

        现场问题（2026-10-12）：有些卡重启（甚至断电冷启动）后才重载固件。操作员在
        第 2 步选「不重启」时，升级后版本自然还是旧版本，于是报告写"升级验证失败：
        版本（实测 X）"—— 一句既没有下一步、也无法与"刷写其实没成功"区分的话。

        现场问题（2026-10-13）：声明 ``power_cycle_required`` 的卡**普通重启不生效**。
        操作员选了「重启」、主机也重启过了，版本依旧没变 —— 旧实现因为
        ``task.reboot_required`` 为真直接返回 ``None``，现场只看到一句"版本不匹配"，
        永远想不到还要**断电冷启动**。所以冷启动声明不受"已选重启"这一条抑制。

        触发条件（缺一不可）：

        1. 三重判据里**只有版本没过**（`health_ok` 与 `config_ok` 都通过）；
        2. 固件声明了**非热生效**的方式（:attr:`FirmwareManifest.effective_activation`）；
        3. 实测版本与升级前基准**规范化后相等** —— 只有"版本压根没变"才与"已写入未激活"
           相符；读不到版本、读到第三个版本都不是这个情形；
        4. 声明 ``reboot_required`` 时，操作员**明确选择不重启**
           （`task.reboot_required is False`）—— 已重启仍没变版本属真实失败，不给提示；
           声明 ``power_cycle_required`` 时**不看**这一条（普通重启本就不生效）。

        **故意不判成功、不改错误码**：`VERIFY_VERSION_MISMATCH` 仍是本次结论
        （错误码是排障入口，不许替换成"更贴切"的那一个）。版本没变既可能是
        "写了没激活"，也可能是"命令返回 0 但什么都没做"—— 两者只能靠**重启/冷启动后
        复验**分开，机器不该替人猜一个结论。
        """
        if not (verdict.health_ok and verdict.config_ok):
            return None
        activation = firmware.effective_activation
        if activation is Activation.HOT_APPLY:
            return None
        # 冷启动声明不受"已选重启"抑制：普通重启不足以激活它，已重启仍没变版本
        # 恰恰是"需要断电冷启动"的现场证据（2026-10-13）。
        if task.reboot_required and activation not in (
            Activation.POWER_CYCLE_REQUIRED,
            Activation.AC_POWER_CYCLE_REQUIRED,
        ):
            return None
        if not actual or not task.original_version:
            return None
        unchanged = version_compare(actual, task.original_version)
        if not unchanged.ok or unchanged.order != 0:
            return None
        if activation is Activation.AC_POWER_CYCLE_REQUIRED:
            how = (
                "AC 完全掉电后生效（activation=ac_power_cycle_required，"
                "**普通重启与带外 chassis power cycle 都不够**）"
            )
            action = "对主机执行 AC 完全掉电（拔电）后重新校验"
            verdict_tail = (
                "与「已刷写、尚未激活」相符（既不是成功，也不是已证实的失败）。"
                f"请{action}确认：届时若仍为 {actual}，则属真实刷写失败，须人工处置。"
                f"{_AC_POWER_OFF_NOTE}"
            )
            if task.reboot_required:
                return (
                    f"归因提示：本固件声明「{how}」；本次已按选择等待了 AC 完全掉电主机回环，"
                    f"但实测版本仍为升级前基准 {actual}，{verdict_tail}"
                )
            return (
                f"归因提示：本固件声明「{how}」，而本次升级选择不重启；"
                f"实测版本仍为升级前基准 {actual}，{verdict_tail}"
            )
        if activation is Activation.POWER_CYCLE_REQUIRED:
            how = "掉电冷启动后生效（activation=power_cycle_required，**普通重启不生效**）"
            action = "断电冷启动后重新校验"
            verdict_tail = (
                "与「已刷写、尚未激活」相符（既不是成功，也不是已证实的失败）。"
                f"请{action}确认：届时若仍为 {actual}，则属真实刷写失败，须人工处置。"
                f"{_POWER_CYCLE_NOTE}"
            )
            if task.reboot_required:
                return (
                    f"归因提示：本固件声明「{how}」；本次已按选择重启主机，"
                    f"但实测版本仍为升级前基准 {actual} —— 普通重启不足以激活，"
                    f"{verdict_tail}"
                )
            return (
                f"归因提示：本固件声明「{how}」，而本次升级选择不重启；"
                f"实测版本仍为升级前基准 {actual}，{verdict_tail}"
            )
        return (
            "归因提示：本固件声明「重启后生效（activation=reboot_required）」，"
            f"而本次升级选择不重启；实测版本仍为升级前基准 {actual}，"
            "与「已刷写、尚未激活」相符（既不是成功，也不是已证实的失败）。"
            f"请重启主机后重新校验确认：届时若仍为 {actual}，则属真实刷写失败，须人工处置"
        )

    @staticmethod
    def _actual_version(device: Device, *, component: Component = Component.FIRMWARE) -> str | None:
        """实测版本：**按组件取对应字段**（组件化升级，2026-10-15）。

        * ``FIRMWARE`` → ``firmware_version``（原始串），无则退回 canonical；
        * ``CPLD`` → ``cpld_version``。

        **不读 Manifest 的目标版本**：Manifest 是"应该有"的声明，验证要比对的是
        "实际有什么"（§10.3）。但**必须**知道正在验哪个组件 —— 拿固件版本去比 CPLD 的
        目标版本，会让每一次 CPLD 升级都在刷完之后被判失败（fail-closed，
        却是一次假失败，现场无从判断该不该重刷）。
        """
        return actual_version_of(device, component=component)

    @staticmethod
    def _canonical_safe(raw: str) -> str:
        """规范化仅用于**展示**；不可解析时原样返回（不影响判定，判定早已 fail-closed）。"""
        try:
            return canonical_version(raw)
        except ValueError:
            return raw

    @staticmethod
    def _health_not_worse(device: Device, task: UpgradeTask) -> bool:
        """健康度不得退化。

        * ``UNKNOWN`` 视作"未知"而非"差"：部分控制器 ``show`` 输出里健康字段依赖
          驱动加载时序，刷完立刻读常为 UNKNOWN。把它当失败会制造大量假失败，
          故 UNKNOWN 不参与比较。
        * ``FAILED`` 一律判失败：这个取值本身就是"设备有问题"，与升级前基线无关——
          升级刚做完就读到 FAILED，无论之前如何都不能算成功。
        * ``DEGRADED`` **不判失败**（V1.25，用户口径"允许降级操作"）：降级阵列上刷固件
          是操作员显式接受的场景，判失败只会把成功报成失败。它仍进 message / payload。
        * ``REBUILDING`` 不算失败：阵列后台重建是正常过程（尤其刷完固件后），
          把它判失败会制造不必要的失败。
        * 其余情形（``OPTIMAL``）通过。
        """
        if device.health is HealthStatus.UNKNOWN:
            return True
        return device.health not in _BAD_HEALTH

    def _compare_configuration(
        self, *, host: Host, task: UpgradeTask, backup: BackupSet, device: Device
    ) -> AdapterResult:
        """配置拓扑比对（复用 :func:`~firmware_manager.core.backup.manager._extract_topology`）。

        需要现场配置快照文本：由 Adapter 读取（见 :meth:`_config_adapter`），与备份产物
        ``config.txt`` 同一口径，由各厂商自己可用的状态命令生成 —— 它**不是**某条叫
        ``show config`` 的命令（storcli / ps3cli 在控制器层都没有这个子命令）。
        未注入 Adapter、或 Adapter 不支持该能力时**返回通过**并说明跳过原因——
        配置比对是**附加**判据（§12），把它缺失当成失败会让所有不支持该能力的
        控制器都升不上去，与"平台须支持多厂商"的目标冲突。
        但跳过原因必须写进 ``message``，让报告能追溯"这台设备没做配置比对"。

        刻意**不**复用 :meth:`BackupManager.compare_config`：那是实例方法，
        而本次比对不需要 Layout / SSH / SFTP 任何一项。为一次纯文本比较去构造
        一个持有传输层的对象，会把"验证"与"备份落盘"耦合起来（验证本可以在
        离线审计场景单独跑）。拓扑提取逻辑仍共用同一实现，保证判据口径一致。
        """
        if backup.config_snapshot is None or not backup.config_snapshot.is_file():
            return AdapterResult.ok(
                message=f"跳过配置比对：缺少配置基线（{backup.directory}），无法判定漂移"
            )
        adapter = self._config_adapter(task)
        if adapter is None:
            return AdapterResult.ok(
                message="跳过配置比对：本设备未绑定 Adapter（未注入 adapter_factory）"
            )
        # 调用**私有** ``_read_config_snapshot(device)``：三个真实 Adapter 都只实现了
        # 这个名字，且需要 device 参数。此前这里按 ``read_config_snapshot()`` 探测，
        # ``hasattr`` 恒为假 —— 于是即使注入了工厂也永远"跳过配置比对"，
        # 升级后的配置漂移（§12 明确要求检测）根本查不出来。
        reader = getattr(adapter, "_read_config_snapshot", None)
        if reader is None:
            return AdapterResult.ok(message="跳过配置比对：本 Adapter 未提供配置读取能力")
        try:
            text = reader(device)
        except Exception as exc:
            return AdapterResult.failed(ErrorCode.CONFIG_DRIFT, f"读取现场配置失败：{exc}")
        if text is None:
            # ``None`` = 读不到现场快照（设备无该能力 / 命令失败）。与"缺基线"一样
            # 属可追溯的跳过，不判失败（附加判据，§12）。
            return AdapterResult.ok(message="跳过配置比对：Adapter 未能读到现场配置快照")
        return compare_topology(
            baseline_text=backup.config_snapshot.read_text(encoding="utf-8", errors="replace"),
            current_text=text,
        )

    def _config_adapter(self, task: UpgradeTask):
        """取本 Task 的 Adapter 实例（用于现场配置读取）；未注入工厂则返回 ``None``。"""
        factory = self._adapter_factory
        if factory is None:
            return None
        return factory(task)


def compare_topology(*, baseline_text: str, current_text: str) -> AdapterResult:
    """比对两份配置快照文本的**拓扑指纹**（§12 配置漂移判据）。

    与 :meth:`BackupManager.compare_config` 共用 :func:`_extract_topology`，
    但对**文本为空**的处理更严格：``current_text`` 为空说明现场读取确实失败了
    （而不是"配置被清空"），此时返回 ``CONFIG_DRIFT`` 而非"跳过"——
    否则"读不到现场配置"会静默算作通过，把真正的漂移掩盖掉。

    差异逐维输出（VD 数量 / RAID level / PD 数量 / PD 位置 / 控制器状态），
    使运维一眼看出被动的是拓扑还是只是状态字段。
    """
    if not (current_text or "").strip():
        return AdapterResult.failed(
            ErrorCode.CONFIG_DRIFT,
            "无法比对配置：现场配置快照为空（读取失败不得视为无漂移）",
        )
    baseline = _extract_topology(baseline_text or "")
    current = _extract_topology(current_text)
    if baseline == current:
        vd_count, _levels, pd_count, _slots, _state = current
        return AdapterResult.ok(
            message=f"配置拓扑一致（VD x{vd_count}, PD x{pd_count}）",
            payload={"vd": vd_count, "pd": pd_count},
        )
    differences = [
        f"{label}：备份 {before!r} → 当前 {after!r}"
        for label, before, after in zip(_TOPOLOGY_LABELS, baseline, current, strict=False)
        if before != after
    ]
    return AdapterResult.failed(
        ErrorCode.CONFIG_DRIFT,
        "配置拓扑与备份不一致：" + "；".join(differences),
        raw=f"baseline={baseline} current={current}",
    )
