"""``Device`` 设备模型（PRD §8）。

**身份与索引解耦（硬约束 2，§8 R1/R24）**：

* ``device_id`` 由 ``pci_address(BDF) → serial → board_id`` 派生，跨重启/重发现保持一致；
* ``controller_index_raw``（``c0`` / ``p0`` / ``psw0`` / ``shca0``…）是本次发现时解析到的
  **厂商逻辑索引**快照，**仅执行期命令定位用**，禁止作身份、主键、目录名；
  Preflight 与命令下发前各解析一次，不一致即 ``CONTROLLER_INDEX_DRIFT``；
* ``metadata`` 里保留的逻辑别名只作展示。
"""

from __future__ import annotations

import re
from typing import Any, Final, Literal

from pydantic import Field, field_validator, model_validator

from ...constants import (
    CONTROLLER_ALIAS_PATTERN,
    Component,
    ControllerMode,
    DeviceType,
    HealthStatus,
)
from ...identity import assert_path_safe, derive_device_id, normalize_pci_address
from ...versioning import canonical_version, is_parsable_version
from .base import FrozenSchemaModel

__all__ = ["Device", "BootDeviceState"]

BootDeviceState = Literal["yes", "no", "unknown"]
"""``is_boot_device`` 三态；``unknown`` 在风险判定中**按 yes 处理**（保守 fail-safe，§17.3 第 1 条）。"""

_PCI_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{4}$")
_ALIAS_RE: Final[re.Pattern[str]] = re.compile(CONTROLLER_ALIAS_PATTERN)


class Device(FrozenSchemaModel):
    """一个硬件产品卡 / 一个逻辑控制器实例（每个逻辑索引独立成对象，独立发现与校验）。"""

    device_id: str | None = Field(
        default=None, description="稳定 ID；缺省时由 pci_address → serial → board_id 派生（§8）"
    )
    host_id: str = Field(min_length=1, description="所属主机（产物目录键 / 外键）")

    device_type: DeviceType
    vendor: str | None = None
    model: str | None = None
    serial: str | None = None

    # ---- PCI 身份：§2.2 六级匹配优先级的前四级 ----
    pci_address: str | None = Field(
        default=None, description="PCI BDF，如 0000:3b:00.0（稳定身份首选）"
    )
    pci_vendor_id: str | None = Field(default=None, description="4 位十六进制")
    pci_device_id: str | None = Field(default=None, description="4 位十六进制")
    subsystem_vendor_id: str | None = Field(default=None, description="4 位十六进制")
    subsystem_device_id: str | None = Field(default=None, description="4 位十六进制")
    board_id: str | None = None
    psid: str | None = Field(default=None, description="产品/板卡标识（如 Mellanox PSID）")
    slot: str | None = Field(default=None, description="物理槽位/端口标识（适配无 BDF 场景）")

    controller_mode: ControllerMode = ControllerMode.UNKNOWN
    is_boot_device: BootDeviceState = Field(
        default="unknown",
        description="是否承载系统启动盘：重启风险确认(§17.3)与执行排序(§16.2)依据",
    )
    controller_index_raw: str | None = Field(
        default=None,
        description="本次发现的厂商逻辑索引快照(c0/p0/psw0/shca0…)：仅执行期定位，禁止作身份",
    )

    # ---- 版本：原始串 + 规范化串（二者不等须告警，§2.3 第 7 条）----
    firmware_version: str | None = Field(default=None, description="Adapter 统一提取的原始版本串")
    firmware_version_canonical: str | None = Field(
        default=None, description="规范化版本，仅用于比较与展示"
    )
    #: CPLD **实测**版本（组件化升级，2026-10-15）。只由声明了 CPLD 组件的 Adapter 填充，
    #: 其余厂商恒为 ``None``。它是"只升 CPLD"这条路径上版本校验的取值来源 ——
    #: 没有它，升级后校验会拿 ``firmware_version`` 去比 CPLD 的目标版本，必然误判失败。
    cpld_version: str | None = Field(
        default=None, description="CPLD 实测版本（仅支持 CPLD 组件的 Adapter 填充）"
    )
    backup_bank_version: str | None = Field(
        default=None,
        description="双镜像 backup bank **实测**版本（§10.3；回滚功能已停用，保留字段）",
    )
    driver_version: str | None = None

    health: HealthStatus = HealthStatus.UNKNOWN
    health_detail: str | None = Field(
        default=None, description="阵列状态明细（Optimal/Degraded/Rebuilding）"
    )

    adapter: str | None = Field(default=None, description="发现本设备的 Adapter 类名（§9）")
    metadata: dict[str, str] = Field(
        default_factory=dict, description="展示用逻辑别名（c0/p0/psw0…），禁止参与身份与目录计算"
    )

    # ---------------- 校验 ----------------
    @field_validator("host_id")
    @classmethod
    def _host_key(cls, value: str) -> str:
        return assert_path_safe(value, "host_id")

    @field_validator("pci_address")
    @classmethod
    def _bdf(cls, value: str | None) -> str | None:
        return normalize_pci_address(value) if value else None

    @field_validator("pci_vendor_id", "pci_device_id", "subsystem_vendor_id", "subsystem_device_id")
    @classmethod
    def _hex4(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.lower()
        if not _PCI_ID_RE.match(normalized):
            msg = f"PCI ID 必须是 4 位十六进制：{value!r}"
            raise ValueError(msg)
        return normalized

    @field_validator("controller_index_raw")
    @classmethod
    def _alias_must_look_like_alias(cls, value: str | None) -> str | None:
        """形态校验走 :data:`CONTROLLER_ALIAS_PATTERN`（**厂商前缀白名单**）。

        ⚠️ 不要在这里写 ``^c\\d+$``：NIC 的编号是 ``p0``、Switch 是 ``psw0``、
        IB 是 ``shca0`` —— 写死 c 前缀会让这些产品线的**整次发现**在
        ``to_devices`` 里抛 ``ValueError``（2026-10-08 现场教训）。
        """
        if value is None:
            return None
        if not _ALIAS_RE.match(value.strip()):
            msg = f"controller_index_raw 应为厂商逻辑索引形态(c0/p0/psw0/shca0…)：{value!r}"
            raise ValueError(msg)
        return value.strip()

    @field_validator("firmware_version_canonical")
    @classmethod
    def _canonical_parsable(cls, value: str | None) -> str | None:
        if value is not None and not is_parsable_version(value):
            msg = f"规范化版本不可解析：{value!r}（禁止猜测，§2.3 第 6 条）"
            raise ValueError(msg)
        return value

    @model_validator(mode="before")
    @classmethod
    def _fill_derived_identity(cls, data: Any) -> Any:
        """派生 ``device_id`` 与规范化版本（在字段校验前完成，保持模型不可变）。

        三标识全缺即拒绝建立身份（禁止用 c0/c1 兜底，§8 R1）。
        """
        if not isinstance(data, dict):
            return data
        payload = dict(data)
        if not payload.get("device_id"):
            payload["device_id"] = derive_device_id(
                pci_address=payload.get("pci_address"),
                serial=payload.get("serial"),
                board_id=payload.get("board_id"),
            )
        raw_version = payload.get("firmware_version")
        if (
            not payload.get("firmware_version_canonical")
            and isinstance(raw_version, str)
            and is_parsable_version(raw_version)
        ):
            payload["firmware_version_canonical"] = canonical_version(raw_version)
        return payload

    @field_validator("device_id")
    @classmethod
    def _device_id_is_path_safe(cls, value: str) -> str:
        return assert_path_safe(value, "device_id")

    # ---------------- 语义辅助 ----------------
    def version_of(self, component: Component = Component.FIRMWARE) -> str | None:
        """本设备在**指定组件**上的实测版本（组件化升级，2026-10-16）。

        这是"组件 → 版本字段"映射的**唯一归属**：CPLD 读 ``cpld_version``，固件主体读
        ``firmware_version``（空则退 canonical）。执行器、校验引擎、计划器都从这里取 ——
        各写一份的话，必然有一天其中一处忘了组件维度，于是"拿固件版本去比 CPLD 目标"，
        每一次 CPLD 升级都在刷完之后被判失败（fail-closed，却是一次假失败，现场无从
        判断该不该重刷）。
        """
        if component is Component.CPLD:
            return (self.cpld_version or "").strip() or None
        return (self.firmware_version or self.firmware_version_canonical) or None

    @property
    def subsystem_id(self) -> str | None:
        """展示用 Subsystem 组合值（``subvendor:subdevice``）。"""
        if self.subsystem_vendor_id and self.subsystem_device_id:
            return f"{self.subsystem_vendor_id}:{self.subsystem_device_id}"
        return None

    @property
    def canonical_matches_raw(self) -> bool:
        """规范化串与原始串是否一致；不一致须记 ``VERSION_CANONICAL_MISMATCH`` 并人工确认（§2.3）。"""
        if not self.firmware_version or not self.firmware_version_canonical:
            return True
        return self.firmware_version == self.firmware_version_canonical

    @property
    def boot_device_for_risk(self) -> bool:
        """``unknown`` 按 ``yes`` 处理 —— 重启类风险保守判定（§17.3）。"""
        return self.is_boot_device in ("yes", "unknown")

    @property
    def array_is_risky(self) -> bool:
        return self.health is not HealthStatus.OPTIMAL

    def identity_snapshot(self) -> dict[str, Any]:
        """``snapshot_hash`` 的输入（§11.2：device_id + pci_address + serial + current_version）。"""
        return {
            "device_id": self.device_id or "",
            "pci_address": self.pci_address or "",
            "serial": self.serial or "",
            "current_version": self.firmware_version or "",
        }

    def display_label(self) -> str:
        """人类可读定位：``BDF (c0)`` —— BDF 为主，逻辑索引仅括注（§19.2）。"""
        if self.controller_index_raw:
            return f"{self.pci_address or self.device_id} ({self.controller_index_raw})"
        return self.pci_address or self.device_id or ""
