"""``Matcher`` —— 按硬件身份优先级匹配 Manifest（PRD §2.2 / §11.1）。

优先级（缺字段即匹配能力退化）：

``PCI Vendor ID → PCI Device ID → Subsystem ID → Board ID / PSID → Model → Controller Mode → Product Hint``

**匹配结果四态（§11.1）**：

=================  ====================================  =======================================
结果                条件                                  计划动作
=================  ====================================  =======================================
唯一命中            按优先级恰好匹配 1 个 Manifest        ``UPGRADE`` / ``SKIP`` / ``BLOCK``
零命中              无任何 Manifest 匹配                  ``NO_MATCH``（``NO_FIRMWARE_MATCH``）
多命中              匹配 ≥2 个                            ``BLOCK``（``AMBIGUOUS_FIRMWARE_MATCH``）
不支持              设备类型无 Adapter（V1.0 NIC/IB）      ``UNSUPPORTED``，只读不刷写
=================  ====================================  =======================================

**禁止自动选取**（尤其禁止"自动取更高版本"）：一个设备命中多个 Manifest 时必须 BLOCK，
由人工消歧后重新 ``plan``（§2.2 硬约束）。
"""

from __future__ import annotations

import re
from enum import Enum

from ...constants import Component, ControllerMode, DeviceType, PlanAction
from ...core.models.device import Device
from ...core.models.manifest import FirmwareManifest

__all__ = ["MatchOutcome", "MatchResult", "Matcher"]


class MatchOutcome(str, Enum):
    UNIQUE = "UNIQUE"
    ZERO = "ZERO"
    AMBIGUOUS = "AMBIGUOUS"
    UNSUPPORTED = "UNSUPPORTED"


class MatchResult:
    """匹配结果（含命中集合与动作建议；不含版本比较结论）。"""

    def __init__(
        self,
        outcome: MatchOutcome,
        candidates: tuple[FirmwareManifest, ...] = (),
        reason: str | None = None,
    ) -> None:
        self.outcome = outcome
        self.candidates = candidates
        self.reason = reason

    @property
    def plan_action_hint(self) -> PlanAction:
        """仅给"匹配层"动作；版本比较（UPGRADE/SKIP/BLOCK）由 Planner 决定。"""
        if self.outcome is MatchOutcome.UNIQUE:
            return PlanAction.UPGRADE  # 待版本比较收敛为 SKIP / BLOCK
        if self.outcome is MatchOutcome.ZERO:
            return PlanAction.NO_MATCH
        if self.outcome is MatchOutcome.UNSUPPORTED:
            return PlanAction.UNSUPPORTED
        return PlanAction.BLOCK

    @property
    def manifest(self) -> FirmwareManifest | None:
        """唯一命中时的 Manifest；其余情形 ``None``（禁止调用方在非唯一情形下取用）。"""
        return self.candidates[0] if self.outcome is MatchOutcome.UNIQUE else None


class Matcher:
    """七级优先级匹配器。

    **优先级是逐级"降级"而非逐级"加权"**：只有在高优先级字段**缺失**时才看下一级，
    绝不出现"PCI 命中但 Board ID 不符仍判命中"的情况。这是本类最关键的行为约定 ——
    加权打分会让一个错误的 Board ID 被正确的 PCI ID 掩盖，而 §2.2 要求的是确定性收窄。
    """

    def __init__(
        self,
        manifests: tuple[FirmwareManifest, ...],
        *,
        component: Component | None = None,
    ) -> None:
        """``component`` = 只在**该组件**的包里匹配（组件化升级，2026-10-15）。

        组件是**硬性分区维度，不是身份优先级**：先按组件把仓库分区，再在分区内跑
        既有的六级收窄（PCI → Board/PSID → Model → Mode）。

        为什么不能把它做成"第七级"：六级是"设备有值才收窄"的**降级**语义，而组件是
        操作员**点名**的确定值 —— 一份 CPLD 包在任何情况下都不该参与固件主体的匹配。
        把它做成优先级级，同卡的两份包就会在"设备/仓库都没报组件"时退化成多命中，
        把本来能升的固件一起判 ``AMBIGUOUS_FIRMWARE_MATCH`` 阻断。

        ``component=None``（既有调用方）**不过滤**，行为与今日逐字一致 ——
        旧计划、旧 CLI 脚本、只读工具都不受影响。
        """
        self._component = component
        self._manifests = (
            manifests
            if component is None
            else tuple(item for item in manifests if item.component is component)
        )
        #: :meth:`candidates_for` 中"因无区分力而未能应用"的首个优先级级名。
        #: 供 :meth:`match` 区分"真不匹配"与"信息不足导致的多命中歧义"。
        self._truncated_at: str | None = None
        #: 截断成因：``"device_missing"`` 或 ``"manifest_unspecified"``。
        self._truncated_because: str | None = None
        #: 可执行的处置指引文本。
        self._truncated_detail: str | None = None

    @property
    def component(self) -> Component | None:
        """本匹配器生效的组件；``None`` = 未按组件分区（既有行为）。"""
        return self._component

    @staticmethod
    def unsupported_reason(device: Device) -> str | None:
        """设备没有可刷写 Adapter 时给出 §11.1 的 UNSUPPORTED 原因；可刷写返回 ``None``。

        抽成独立方法：``TaskRunner._match`` 的**计划锁定分支**（计划点名了
        ``firmware_id``，不做全库比对）也必须走同一条判据与同一句文案 ——
        两处各写一份必然漂移，漂移的表现是"直连能拦、计划路径放行"。

        判据走 ``registry.has_flashing_adapter`` —— "名字能在注册表里查到"，
        而不是"名字非空"：只读 PCI 兜底的 ``PciFallback`` 名字非空却**不是** Adapter。
        """
        from ...adapters.registry import has_flashing_adapter

        if has_flashing_adapter(device):
            return None
        return (
            f"设备类型 {device.device_type.value} 没有可用的 Adapter 实现"
            "（或本设备只有 lspci 级别的只读发现，如 adapter=PciFallback）："
            "仅只读发现，不参与刷写（§11.1）"
        )

    def match(self, device: Device) -> MatchResult:
        """逐优先级匹配。

        ``controller_mode`` 必须参与判定：同型号 RAID 与 IT 模式固件包不通用（§2.2 R38），
        错刷会导致整卡不可用。
        """
        # 类型前置：V1.0 的 NIC / IB 无 Adapter，只读发现后一律 UNSUPPORTED（附录 N1）。
        # 判据收在 :meth:`unsupported_reason` —— ``TaskRunner._match`` 的计划锁定分支
        # 必须用同一条判据与同一句文案（两处各写一份必然漂移）。
        unsupported = self.unsupported_reason(device)
        if unsupported is not None:
            return MatchResult(MatchOutcome.UNSUPPORTED, reason=unsupported)

        candidates = self.candidates_for(device)
        truncated_at = self._truncated_at
        truncated_detail = self._truncated_detail

        if not candidates:
            missing = [key for key, value in self.identity_keys(device).items() if not value]
            return MatchResult(
                MatchOutcome.ZERO,
                reason=(
                    "仓库中无匹配 Manifest（NO_FIRMWARE_MATCH）"
                    + (f"；设备侧缺失身份字段：{missing}" if missing else "")
                ),
            )
        if len(candidates) > 1:
            ids = ", ".join(sorted(item.id for item in candidates))
            head = f"命中 {len(candidates)} 个 Manifest（{ids}）"
            reason = (
                f"{head}，无法唯一确定：{truncated_detail}"
                if truncated_at and truncated_detail
                else f"{head}：仓库声明重叠，须人工消歧"
            )
            return MatchResult(
                MatchOutcome.AMBIGUOUS,
                candidates=candidates,
                reason=(
                    f"{reason}；禁止自动选取（尤其禁止自动取更高版本），"
                    "消歧后请重新执行 plan（§2.2 歧义即阻断硬约束）"
                ),
            )
        return MatchResult(MatchOutcome.UNIQUE, candidates=candidates)

    def candidates_for(self, device: Device) -> tuple[FirmwareManifest, ...]:
        """返回全部命中项（多命中时供人工消歧展示，不做任何自动挑选）。

        **核心语义：优先级 = 逐级收窄，但只应用"有区分力"的级。**

        每一级在"上一级存活集合"上做收窄，而不是把各级当独立条件求与。判据如下
        （§2.2 的硬约束是"歧义即阻断"，据此推导）：

        * 设备在某一级**有**值 → 应用过滤（与 Manifest 声明比对）。
        * 设备在某一级**无**值 → 该级对本次匹配无区分力，**跳过**，保留上一级结果。
          但若上一级结果仍多于 1 份，说明"其余候选本应由这一级区分开"，
          于是产生**歧义**，必须交人工消歧 → 通过 :attr:`MatchResult.outcome` 的
          ``AMBIGUOUS`` 暴露，而不是靠这里返回空集。

        因此本方法返回"可达的最窄集合"，最终判定由 :meth:`match` 依据集合大小与
        该集合是否"被截断于缺失级"给出。同时用 ``_truncated_at`` 记录被跳过的首个级，
        供 ``match`` 判断是"真不匹配"还是"信息不足导致的歧义"。
        """
        self._truncated_at = None
        if not device.adapter:
            return ()
        remaining = self._narrow_by_device_type(device)
        if not remaining:
            return ()

        # 逐级：有区分力才应用；无区分力且集合仍 >1 则记下截断点
        levels = (
            ("pci", self._narrow_by_pci),
            ("board", self._narrow_by_board),
            ("model", self._narrow_by_model),
            ("mode", self._narrow_by_mode),
        )
        for level_name, narrow in levels:
            next_pool = narrow(device, remaining)
            if next_pool == remaining:
                # 本级无区分力。两种成因需分别记录 —— 处置方式完全不同：
                #   (a) 设备缺该级字段 → 采集能力问题，须补采集字段；
                #   (b) 设备有字段但仓库未声明该级 → 仓库声明问题，须补 Manifest。
                if len(remaining) > 1 and self._truncated_at is None:
                    self._truncated_at = level_name
                    self._truncated_because = (
                        "device_missing"
                        if self._device_has_no_field_for(device, level_name)
                        else "manifest_unspecified"
                    )
                    self._truncated_detail = self._describe_truncation(
                        device, level_name, remaining
                    )
                continue
            if not next_pool:
                # 本级有区分力但全灭 → 真不匹配（设备在该级报了值与所有声明都不符）
                return ()
            remaining = next_pool
        return tuple(remaining)

    @staticmethod
    def _device_has_no_field_for(device: Device, level_name: str) -> bool:
        """该级设备侧是否**完全没有可用于判定的字段**（而非"有字段但仓库未声明"）。"""
        if level_name == "pci":
            return not any(
                (
                    device.pci_vendor_id,
                    device.pci_device_id,
                    device.subsystem_vendor_id,
                    device.subsystem_device_id,
                )
            )
        if level_name == "board":
            return not (device.board_id or device.psid)
        if level_name == "model":
            return not device.model
        if level_name == "mode":
            return device.controller_mode is ControllerMode.UNKNOWN
        return True  # pragma: no cover - 级名由本类内部固定枚举

    @staticmethod
    def _describe_truncation(device: Device, level_name: str, pool: list[FirmwareManifest]) -> str:
        """给出可执行的处置指引（指向"补采集"还是"补仓库声明"）。"""
        if level_name == "pci":
            have = [
                name
                for name, value in (
                    ("Vendor", device.pci_vendor_id),
                    ("Device", device.pci_device_id),
                    ("Subsystem Vendor", device.subsystem_vendor_id),
                    ("Subsystem Device", device.subsystem_device_id),
                )
                if value
            ]
            if have:
                return (
                    f"设备已采集 {('、'.join(have))}，但 {len(pool)} 个候选在这些字段上声明重叠："
                    "请为仓库补充可区分的 Subsystem 声明，或人工指定 Manifest"
                )
            return "设备未采集到任何 PCI 身份字段：请检查 Adapter 的采集实现（§8）"
        if level_name == "board":
            return (
                "设备未采集到 Board ID / PSID：请补采集（Adapter 的 board_id/psid 字段），"
                "或人工指定 Manifest"
            )
        if level_name == "model":
            return "设备未采集到 Model：请补采集，或人工指定 Manifest"
        return "设备 Controller Mode 未知（无法判定 RAID/IT）：请先确认控制器模式再重试 plan（§2.2 R38）"

    @staticmethod
    def manifest_matches_device(manifest: FirmwareManifest, device: Device) -> bool:
        """这台机器上的某个设备，**可能**由这份 Manifest 负责吗？（分发范围判定用）

        与 :meth:`match` 的分工是刻意的：

        * :meth:`match` 回答"该刷哪一份"，前提是**已扫过机器**、手里有设备全量字段，
          并且把"歧义"和"信息不足"分别判成阻断与降级 —— 它是执行期的判据；
        * 本方法回答"**要不要把这份固件送到这台机器**"，发生在扫描**之前**
          （只有 lspci 级别的 PCI ID，读不到版本、常常也读不到型号），
          因此只按"有区分力的身份字段"做**相容性**判定，绝不产出"歧义"这种结论。

        判据与 :meth:`candidates_for` 同一口径（逐级收窄、缺值即退化），
        但把"不匹配"的边界定得更宽 —— 只认**确定冲突**：

        * 设备类型不符 → 不匹配（类型是确定值，Adapter 已按类型分派）；
        * 设备报了 PCI ID，而 Manifest 声明的 PCI 全是别的卡 → 不匹配；
          Manifest 未声明 PCI（可能只有型号/PSID）→ 保留，不算冲突；
        * 设备报了型号，Manifest 声明了型号且都不相符 → 不匹配
          （型号字符串匹配沿用具名兜底：``9500-8i`` 命中 ``HBA 9500-8i``）。

        **宁可多送，不可漏送**：任何一项"读不到"都只让判据退化、不让它判否。
        多送一台只是白拷几百 MB；漏送一台会让"计划里要刷的那台机器上手头没有固件"，
        而那是执行期才会暴露的失败。
        """
        if device.device_type != manifest.device_type:
            return False

        if device.pci_vendor_id and device.pci_device_id:
            declared = [
                (_norm(pci.vendor), _norm(pci.device))
                for pci in manifest.identity.pci
                if pci.device
            ]
            if declared and not any(
                vendor == _norm(device.pci_vendor_id) and dev == _norm(device.pci_device_id)
                for vendor, dev in declared
            ):
                return False

        if device.model and manifest.identity.models:
            target = _norm(device.model)
            declared_models = tuple(_norm(item) for item in manifest.identity.models if item)
            if declared_models and not any(
                _model_affinity(declared, target) for declared in declared_models
            ):
                return False
        return True

    @staticmethod
    def identity_keys(device: Device) -> dict[str, str | None]:
        """设备侧**用于匹配**的身份键 → 值（缺值即 None）。

        这里只放设备自己报出来的身份。曾经还有一个
        product_hint: device.metadata.get("product_hint") —— 它**恒为 None**：
        product_hint 是 Host / Manifest 上的辅助字段（Host.product_hint、
        Manifest.product_hints），Adapter 从不往 Device.metadata 里写它。于是每个
        NO_MATCH 的原因文案都多出一句“设备侧缺失身份字段：['product_hint']”，把排障
        引向一个设备上根本不存在的字段（P1-12）。

        辅助提示要参与匹配，入口在 discovery 的 product_hint=mock 分支，不在 Matcher。
        """
        return {
            "pci_vendor_id": device.pci_vendor_id,
            "pci_device_id": device.pci_device_id,
            "subsystem_vendor_id": device.subsystem_vendor_id,
            "subsystem_device_id": device.subsystem_device_id,
            "board_id": device.board_id,
            "psid": device.psid,
            "model": device.model,
            "controller_mode": (
                device.controller_mode.value
                if device.controller_mode is not ControllerMode.UNKNOWN
                else None
            ),
        }

    # ==================================================================
    # 逐级收窄
    # ==================================================================
    def _narrow_by_device_type(self, device: Device) -> list[FirmwareManifest]:
        """设备类型必须一致：RAID Manifest 不得匹配到 HBA 设备（反之亦然）。"""
        want = device.device_type
        want_value = want.value if isinstance(want, DeviceType) else str(want)
        return [
            item
            for item in self._manifests
            if _as_value(getattr(item, "device_type", None)) in (None, want_value)
        ]

    def _narrow_by_pci(
        self, device: Device, pool: list[FirmwareManifest]
    ) -> list[FirmwareManifest]:
        """第 1–3 级：Vendor → Device → Subsystem。

        设备侧**有值**的字段才参与收窄（无值 → 该字段无区分力，全部保留，
        由 :meth:`candidates_for` 记入截断点）。这与 §2.2 的意图一致：
        优先级是用来"收窄"的，缺失即退化，退化表现为可能的歧义而非错配。
        """
        result = _filter_pci_field(pool, "vendor", device.pci_vendor_id)
        result = _filter_pci_field(result, "device", device.pci_device_id)
        result = _filter_pci_field(result, "subvendor", device.subsystem_vendor_id)
        return _filter_pci_field(result, "subdevice", device.subsystem_device_id)

    def _narrow_by_board(
        self, device: Device, pool: list[FirmwareManifest]
    ) -> list[FirmwareManifest]:
        """第 4 级：Board ID / PSID。

        与 PCI 各级同构：**只剔除"双方都有值且不相等"的声明**，任一方缺值即相容。

        为什么不能"双方皆缺则跳过、否则要求命中"：``PSID`` 与 ``Board ID`` 是两类
        不同的标识（前者多见于网卡，后者多见于 RAID 卡），设备通常只报其中一个。
        把它们并入同一个集合后做"命中即保留"，会让设备报 ``PSID`` 时把"只声明了
        Board ID"的正确 Manifest 判成不匹配 —— 该级随即全灭，整台设备被误判
        ``NO_MATCH``（比"多命中阻断"更危险：它静默地把该刷的设备从计划里删掉了）。

        声明侧同时登记 ``board_ids`` 与 ``psids``：``board_id`` 与 PSID 均为非空值时
        说明两者都是该设备的身份标识，任一声明命中即相容（"或"语义）。
        """
        declared_boards = _norm(device.board_id)
        declared_psids = _norm(device.psid)
        if not declared_boards and not declared_psids:
            # 设备侧两级都无值 → 本级无区分力，全部保留（与 PCI 级一致）
            return pool

        result: list[FirmwareManifest] = []
        for item in pool:
            board_hit = _identity_compatible(item.identity.board_ids, declared_boards)
            psid_hit = _identity_compatible(item.identity.psids, declared_psids)
            board_declared = bool(item.identity.board_ids)
            psid_declared = bool(item.identity.psids)
            if not (board_declared or psid_declared):
                result.append(item)  # 声明侧未给出本级身份 → 不相斥
                continue
            # 有值的一侧必须相容；两侧都声明了身份则任一侧命中即可（或语义）
            if declared_boards and declared_psids:
                if board_hit or psid_hit:
                    result.append(item)
            elif declared_boards:
                if board_hit:
                    result.append(item)
            elif psid_hit:
                result.append(item)
        return result

    def _narrow_by_model(
        self, device: Device, pool: list[FirmwareManifest]
    ) -> list[FirmwareManifest]:
        """第 5 级：Model（设备侧无 model 时跳过本级，保留上层结果）。

        ``Model`` 是**最末端的辅助判据**，两侧取值天然不可比：设备侧来自厂商工具
        （Broadcom ``Product Name`` 形如 ``MegaRAID 9440-8i``），仓库侧是人工登记的
        短名（形如 ``9440-8i``）。故与 PCI 级一致，**只剔除"双方都有值且互不包含"的
        声明**：冒号、连字符、大小写差异不应把正确包判成不匹配。

        不这样做的话该级会**恒为全灭**：Adapter 只要上报了 ``model``（RAID Adapter
        必然上报，见 ``adapters/broadcom/raid.py``），所有"已声明 models"的 Manifest
        都因字符串不等被剔除，而声明 ``models`` 的仓库又往往不止一份 ——
        整台设备被判 ``NO_MATCH``，静默地从计划中消失。

        声明侧**未给出** ``models`` 时不判为不符：那属"仓库未声明本级"，
        应由"多命中 → 歧义阻断"接手（§2.2），而不是在这里直接排除。
        """
        if not device.model:
            return pool
        target = _norm(device.model)
        declared_pool = [item for item in pool if item.identity.models]
        if not declared_pool:
            return pool
        result = [
            item
            for item in declared_pool
            if any(_model_affinity(_norm(declared), target) for declared in item.identity.models)
        ]
        # 未声明 models 者一并保留：声明更弱（无区分力），按 §2.2 交歧义判定处理。
        result.extend(item for item in pool if not item.identity.models)
        return result

    def _narrow_by_mode(
        self, device: Device, pool: list[FirmwareManifest]
    ) -> list[FirmwareManifest]:
        """第 6 级：Controller Mode。

        设备侧 ``UNKNOWN`` 时**不收窄** —— 因为设备模式本就未知，此时强行比对会把
        所有 Manifest 全部排除（RAID/IT 都不等于 UNKNOWN），导致本可升级的卡被判 NO_MATCH。
        真实的一致性只能由 Adapter 的 ``preflight`` 在接触硬件时把关（HBA 侧已实现）。
        """
        if device.controller_mode is ControllerMode.UNKNOWN:
            return pool
        target = device.controller_mode.value
        return [
            item
            for item in pool
            if not item.identity.controller_modes
            or any(mode.value == target for mode in item.identity.controller_modes)
        ]


# ======================================================================
# 模块级工具
# ======================================================================
def _as_value(value: object) -> str | None:
    if value is None:
        return None
    return getattr(value, "value", str(value))


def _norm(value: str | None) -> str:
    """身份串归一：去空白、统一小写。``0000:3B:00.0`` 与 ``0000:3b:00.0`` 必须等价。"""
    return (value or "").strip().lower()


def _filter_pci_field(
    pool: list[FirmwareManifest],
    field: str,
    device_value: str | None,
) -> list[FirmwareManifest]:
    """按单个 PCI 字段收窄。

    * 设备侧**无值** → 该字段无区分力，原样返回（不剔除任何候选）。
    * 设备侧**有值** → 保留"声明了该字段且值相等"的 Manifest，以及"未声明该字段"的
      （声明更弱者也相容）。声明了该字段但值不等的被剔除。

    注意第 2 条中"未声明该字段也保留"的必要性：某份 Manifest 只声明了 Vendor+Device，
    它并不排斥任何 Subsystem；若因另一份更具体的 Manifest 声明了 Subsystem 就把这份
    也剔除，会错误地缩小仓库表达能力。二者并存的结果就是"多命中"，由 §2.2 的
    "歧义即阻断"接手 —— 这正是该硬约束存在的意义。
    """
    if not device_value:
        return pool
    target = _norm(device_value)
    result: list[FirmwareManifest] = []
    for item in pool:
        declared = [
            _norm(getattr(pci, field, None))
            for pci in item.identity.pci
            if getattr(pci, field, None)
        ]
        if not declared or target in declared:
            result.append(item)
    return result


def _identity_compatible(declared: tuple[str, ...], device_value: str) -> bool:
    """声明集合与设备取值是否相容（任一方无值即相容）。

    * 设备无值 → ``True``（该级无区分力，不剔除任何声明）。
    * 声明侧为空 → ``True``（仓库未声明本级，由歧义判定接手）。
    * 两侧都有值 → 只要有一个声明与设备值相等即相容。
    """
    if not device_value:
        return True
    if not declared:
        return True
    return any(_norm(item) == device_value for item in declared)


def _model_affinity(declared: str, device_value: str) -> bool:
    """模型名"亲和"判定：相等，或任一方完整包含另一方（去掉分隔符后比较）。

    ``Model`` 是 §2.2 最低优先级判据，厂商工具产出（``MegaRAID 9440-8i``）与仓库
    人工登记短名（``9440-8i``）在分隔符与修饰词上必然有差异，等值比较会让该级恒定失败。
    这里只放宽"同一型号的不同写法"，不引入任何模糊匹配：双方都必须自带非空主体串。
    """
    if not declared or not device_value:
        return False
    if declared == device_value:
        return True
    left = re.sub(r"[^0-9a-z]", "", declared)
    right = re.sub(r"[^0-9a-z]", "", device_value)
    if not left or not right:
        return False
    return left in right or right in left
