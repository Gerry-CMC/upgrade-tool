"""计划一致性硬校验（PRD §11.3 R34）——``upgrade --plan`` 执行任何刷写前的强制关卡。

**"计划即依据"不等于"盲信可编辑的 YAML"**。执行前必须重新 Discovery 并逐 Task 校验，
任一项不符 → 该 Task 置 ``STALE_PLAN`` 并 BLOCK，**禁止继续执行**：

===  ============================================================================
 ①   ``device_id`` 存在
 ②   ``pci_address`` 与 ``serial`` 一致
 ③   ~~``current_version`` 与 plan 记录一致~~ —— **V1.25 停用**（见下）
 ④   ``firmware_sha256`` 与仓库实际文件一致（防计划后被换包）
 ⑤   ``snapshot_hash`` / ``firmware_repo_hash`` 可比对
===  ============================================================================

⚠️ **V1.25（2026-10-06）起不再做版本对比**（用户口径："删除所有版本对比校验，
允许降级操作"）。③ 的判定逻辑整体注释保留在 :meth:`PlanConsistencyCheck.check_current_version`
里，但**不再参与** ``verify()``。保留 ①② 这两项身份判据的理由：它们防的是"刷错卡"
（卡被拔了 / 换了槽位 / 换了另一张卡），与版本高低无关；而"设备当前版本变了"
在 V1.14 起就已经不再决定动作，拿它拦路只会误伤 —— 最典型的是
**同一张物理卡的多个控制器**：c1 刷完复位会让 c0 的计划基线一起变，
轮到 c0 时被判"计划过期"（现场 ``JOB-20260930T014344-GERRY-PC-001``）。

``STALE_PLAN`` 仍可由 ①②④⑤ 触发，状态机语义不变。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ...constants import COMPONENT_LABELS, Component, ErrorCode
from ...core.models.device import Device
from ...core.models.manifest import FirmwareManifest
from ...core.models.plan import UpgradePlanEntry

# ③ 已停用，version_compare 不再需要（保留导入会变成未使用导入）。
# from ...versioning import version_compare

__all__ = ["ConsistencyViolation", "PlanConsistencyCheck"]


@dataclass(frozen=True, slots=True)
class ConsistencyViolation:
    """一项不符（错误码恒为 ``STALE_PLAN``，``detail`` 仅定位，不作错误契约）。"""

    device_id: str
    check_index: int
    detail: str
    error_code: ErrorCode = ErrorCode.STALE_PLAN


class PlanConsistencyCheck:
    def __init__(self, *, firmware_repo_hash: str, snapshot_hash: str) -> None:
        self._repo_hash = firmware_repo_hash
        self._snapshot_hash = snapshot_hash

    def verify(
        self,
        entry: UpgradePlanEntry,
        *,
        live_device: Device | None,
        repo_manifest: FirmwareManifest | None,
        repo_file_sha256_by_component: Mapping[Component, str | None],
    ) -> list[ConsistencyViolation]:
        """跑满各项并返回全部不符项（**不短路**：让运维一次看清差在哪几处）。

        各项**全部跑完**而不在首个不符处返回，是因为这些不符常常成因果关系
        （设备消失了，后面身份/哈希自然也对不上）。全部列出能让运维一次性判断
        是"卡被拔了"（①② 都报）还是"仓库被换了包"（仅 ④ 报），
        避免来回多轮排查。**任一项非空即整体 STALE_PLAN，禁止继续执行。**

        ④ 是**逐组件**的（2026-10-16）：CPLD + 固件同升时每个锁定了包的组件各查
        一份 —— 只查主体那一份会让"CPLD 包被换"静默漏过，而那正是本项存在的唯一
        理由。调用方按 ``Component`` 给出各组件在仓库里的实际文件哈希（``None``
        = 该组件此刻读不到，按 fail-closed 报 STALE_PLAN，不跳过）。

        ⚠️ **V1.25 起 ③（当前版本与计划基线一致）不再执行** —— 见模块 docstring。
        """
        checks = (
            self.check_device_exists(entry, live_device),
            self.check_identity(entry, live_device),
            # ③ 版本对比已停用（V1.25，用户口径"删除所有版本对比校验"）。
            # 方法体保留在下面，恢复时把它加回这个元组即可。
            # self.check_current_version(entry, live_device),
            *self.check_firmware_hashes(
                entry, repo_file_sha256_by_component=repo_file_sha256_by_component
            ),
            self.check_hashes(entry, repo_manifest=repo_manifest),
        )
        return [item for item in checks if item is not None]

    # ---- 五项子检查（各自可单测，§28 "STALE_PLAN 触发的五种不符情形"）----
    def check_device_exists(
        self, entry: UpgradePlanEntry, live_device: Device | None
    ) -> ConsistencyViolation | None:
        """① ``device_id`` 在本次发现中仍存在。

        设备不存在可能是"卡被拔出"或"身份派生结果变了"（如 BDF 变化且无 serial 兜底）。
        两者都意味着计划里记的这台设备不能按原样刷写。
        """
        if live_device is None:
            return ConsistencyViolation(
                device_id=entry.device_id,
                check_index=1,
                detail=(
                    f"计划中的 device_id={entry.device_id} 在本次发现结果中不存在"
                    "（卡可能已拔出，或其稳定身份派生结果已变）"
                ),
            )
        return None

    def check_identity(
        self, entry: UpgradePlanEntry, live_device: Device | None
    ) -> ConsistencyViolation | None:
        """``pci_address`` + ``serial`` 双保险比对（§11.3 检查 ② 的全部内容）。

        双保险的必要性：单看 BDF 会漏掉"同一槽位换了另一张卡"；单看 serial
        会漏掉"同一张卡插到了别的槽位"（而 Adapter 命令按 BDF/索引定位，
        槽位变了意味着命令可能打到别的卡）。二者**都必须一致**。

        **刻意不比 ``device_id``**：它按 ``BDF → serial → board_id`` **派生**，
        而 ``upsert_devices`` 明确让同一 ``(host_id, pci_address)`` 沿用旧名字
        （见其 docstring："插槽没变就不该换身份"）。于是"上次扫描没读到序列号、
        这次读到了"会让**库里**的名字（``d-…-c1_00_0``）与**实测**派生的名字
        （``d-…-c1_00_0-P020102200000017``）不同，而这是**同一张卡**。
        按 id 判等会把这种正常情形整批判成 ``STALE_PLAN``（症状：扫得出来、刷不动）。

        安全性并没有降低：**是不是同一张卡**由 BDF + serial 判定（正是本检查），
        **它还在不在**由检查 ① 判定 —— §11.3 的检查 ② 也只要求这两项一致。
        """
        if live_device is None:
            return None  # ① 已报，此处不重复报同一根因
        mismatches: list[str] = []
        if entry.pci_address and live_device.pci_address:
            if _norm(entry.pci_address) != _norm(live_device.pci_address):
                mismatches.append(
                    f"pci_address 计划={entry.pci_address} 实测={live_device.pci_address}"
                )
        elif entry.pci_address and not live_device.pci_address:
            mismatches.append(f"pci_address 计划={entry.pci_address} 但实测为空（身份退化）")
        if entry.serial and live_device.serial:
            if _norm(entry.serial) != _norm(live_device.serial):
                mismatches.append(f"serial 计划={entry.serial} 实测={live_device.serial}")
        elif entry.serial and not live_device.serial:
            mismatches.append(f"serial 计划={entry.serial} 但实测为空（身份退化）")
        if mismatches:
            return ConsistencyViolation(
                device_id=entry.device_id,
                check_index=2,
                detail="身份不符：" + "；".join(mismatches),
            )
        return None

    #     def check_current_version(
    #         self, entry: UpgradePlanEntry, live_device: Device | None
    #     ) -> ConsistencyViolation | None:
    #         """用 ``version_compare`` 判等（规范化相等即可，避免 OEM 后缀误报）。
    #
    #         **禁止字符串比较**：``5.20`` 与 ``5.20.0.0``、``5.20.0.0-0025`` 与
    #         ``5.20.0.0_0025`` 在语义上相等，字符串比较会把它们判为不符，
    #         导致每次 plan 后立即 STALE_PLAN。反之若计划后有人手动升过级，
    #         这里必须能发现（那才是真 STALE）。
    #
    #         ⚠️ **V1.25 停用**：版本对比不再拦路（用户口径"删除所有版本对比校验，
    #         允许降级操作"）。恢复方式：把 ``verify()`` 里那一行注释解开，
    #         并把模块顶部的 ``from ...versioning import version_compare`` 加回来。
    #         """
    #         if live_device is None:
    #             return None
    #         planned = entry.current_version
    #         actual = live_device.firmware_version
    #         if not actual:
    #             return ConsistencyViolation(
    #                 device_id=entry.device_id,
    #                 check_index=3,
    #                 detail=f"计划期 current_version={planned}，但执行期无法读取实测版本（fail-closed）",
    #             )
    #         order = version_compare(actual, planned)
    #         if order.error_code is not None:
    #             return ConsistencyViolation(
    #                 device_id=entry.device_id,
    #                 check_index=3,
    #                 detail=(
    #                     f"版本无法比较（fail-closed）：计划={planned!r} 实测={actual!r}"
    #                     f"（{order.error_code.value}）"
    #                 ),
    #             )
    #         if order.order != 0:
    #             return ConsistencyViolation(
    #                 device_id=entry.device_id,
    #                 check_index=3,
    #                 detail=(
    #                     f"当前版本已变化：计划={planned} 实测={actual}"
    #                     "（计划生成后设备被改过，须重新 plan）"
    #                 ),
    #             )
    #         return None

    def check_firmware_hashes(
        self,
        entry: UpgradePlanEntry,
        *,
        repo_file_sha256_by_component: Mapping[Component, str | None],
    ) -> list[ConsistencyViolation]:
        """④ 仓库里**每个**锁定组件的包 == 计划锁定的哈希（防计划后被换包）。

        逐组件而不是只查主体：同升时"只查固件那一份"会让 **CPLD 包被换掉**静默漏过
        （规格 §6 最要防的静默漏刷）。不锁定包的组件（非 UPGRADE / 纯观察组件）不参与。
        单组件的现场文案**逐字不变**（``multi`` 才把组件名写进 detail）。
        """
        locked = [item for item in entry.components if item.image_sha256]
        multi = len(locked) > 1
        violations: list[ConsistencyViolation] = []
        for item in locked:
            name = COMPONENT_LABELS.get(item.component, item.component.value)
            # 单组件的两句话是现场与既有日志在读的原文，逐字保留；多组件才把组件名写进去。
            package = f"{name}包" if multi else "固件文件"
            hashed = f"{name}包" if multi else "固件"
            actual = repo_file_sha256_by_component.get(item.component)
            if actual is None:
                detail = (
                    f"计划锁定的{package}不可读（firmware_id={item.manifest_id}）："
                    "无法验证仓库未被换包，fail-closed"
                )
            elif _norm(actual) != _norm(item.image_sha256):
                detail = (
                    f"仓库{hashed}哈希已变：计划={item.image_sha256} 实测={actual}"
                    "（计划生成后仓库文件被替换，绝对禁止按旧计划刷写）"
                )
            else:
                continue
            violations.append(
                ConsistencyViolation(device_id=entry.device_id, check_index=4, detail=detail)
            )
        return violations

    def check_hashes(
        self,
        entry: UpgradePlanEntry,
        *,
        repo_manifest: FirmwareManifest | None = None,
    ) -> ConsistencyViolation | None:
        """``snapshot_hash`` / ``firmware_repo_hash`` 与 Job 留存值比对。

        这两个哈希是"计划所依据的世界状态"指纹：仓库整体与设备快照集合。
        任一变化都意味着计划的前提已失效 —— 哪怕目标设备本身没变，
        因为**同一份计划里其他设备**的依据可能已经失效，整份计划需重生成。
        """
        problems: list[str] = []
        if not self._snapshot_hash:
            problems.append("Job 未留存 snapshot_hash，无法比对（fail-closed）")
        if not self._repo_hash:
            problems.append("Job 未留存 firmware_repo_hash，无法比对（fail-closed）")
        if (
            repo_manifest is not None
            and repo_manifest.repo_hash
            and self._repo_hash
            and _norm(repo_manifest.repo_hash) != _norm(self._repo_hash)
        ):
            problems.append(
                f"仓库哈希已变：Job留存={self._repo_hash} 当前={repo_manifest.repo_hash}"
            )
        if problems:
            return ConsistencyViolation(
                device_id=entry.device_id,
                check_index=5,
                detail="计划依据哈希校验失败：" + "；".join(problems),
            )
        return None


# ======================================================================
# 模块级工具
# ======================================================================
def _norm(value: str | None) -> str:
    """归一：去空白 + 小写。哈希与 BDF / serial 比较都大小写不敏感。"""
    return (value or "").strip().lower()
