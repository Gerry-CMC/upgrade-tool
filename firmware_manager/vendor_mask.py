"""全局厂商脱敏表 ``config/vendor_mask.yaml`` 的加载。

**这张表为什么存在**（与 products.yaml 的 ``display_vendor`` 解耦）：
``display_vendor`` 挂在具体型号行上，型号行一旦被注释 / 删除，脱敏就跟着失效。
可设备发现是**硬件驱动**的（ibstat 枚举、lspci class 兜底），身份回填来自**固件仓库
manifest**（:mod:`firmware_manager.pci_catalog` 以 manifest 的 ``identity.pci`` 为权威
身份表），两者都不看 products.yaml —— 于是「注释掉的产品扫描时反而露出真名」：
manifest 里的 ``vendor: sugon`` 被回填进设备行，而没有任何活的 product 去洗它。

本模块把「哪些真实厂商名不能出现在客户可见界面」这件事从**型号维度**抬到
**厂商维度**，独立于 products.yaml 的存活状态。加载结果是一份 ``{小写厂商名: 展示名}``
映射（展示名三态与 ``display_vendor`` 一致：中性名 / ``""`` 隐藏 / 不登记=不洗），
交由 :func:`firmware_manager.product_scope.build_vendor_log_mask` 合并进日志与展示
用的脱敏规则，在**所有客户可见出口**出图前统一洗一遍。

**本模块只做纯加载**：不建连、不写盘、不碰 SQLite。读不到文件返回空映射
（``{}`` = 没有全局脱敏需求，行为与引入本表之前完全一致）。单行坏值只跳过那一行
并记入 ``problems``（与 products.yaml 同一容错口径 —— 一张坏行不该让整表失效）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import yaml

from .config_codec import is_own_config, read_config_text

__all__ = [
    "DEFAULT_VENDOR_MASK_RELATIVE",
    "VENDOR_MASK_VERSION",
    "VendorMaskTable",
    "load_vendor_mask",
    "vendor_mask_path_for",
]

#: 当前支持的表版本；不一致时按当前版本尽力解析并报 problem（与 catalog 同一策略）。
VENDOR_MASK_VERSION: Final[int] = 1

#: 无 settings 时的兜底路径（相对当前工作目录）；与 products.yaml 同放 ``config/``。
DEFAULT_VENDOR_MASK_RELATIVE: Final[str] = "config/vendor_mask.yaml"


@dataclass(frozen=True, slots=True)
class VendorMaskTable:
    """解析后的全局厂商脱敏表。

    ``vendors`` 是 ``{小写真实厂商名: 展示名}``：展示名为 ``""`` 表示**隐藏**（客户侧
    不显示厂商名），非空串表示中性名；**不在键里的厂商 = 不洗**。大小写统一收成小写，
    因为匹配不区分大小写（表里可能写 ``sugon``，而设备 / manifest 报的是 ``Sugon``）。
    """

    vendors: dict[str, str] = field(default_factory=dict)
    source: Path | None = None
    problems: tuple[str, ...] = ()
    #: 本表是否来自**封存来源**（内置载荷 / 明文旁的 ``.enc``），而不是明文 YAML。
    #: 客户版恒为 ``True``、开发机恒为 ``False`` —— 判据就是"明文文件在不在"
    #: （见 :mod:`firmware_manager.config_codec`）。语义与
    #: :attr:`firmware_manager.catalog.ProductCatalog.sealed` 完全一致。
    sealed: bool = False

    def __bool__(self) -> bool:
        """有任一脱敏条目才算「非空表」（空表与没配等价）。"""
        return bool(self.vendors)


def vendor_mask_path_for(settings_path: str | Path | None) -> Path:
    """由 ``settings.yaml`` 的位置推出全局脱敏表路径（``<其父目录>/vendor_mask.yaml``）。

    与 :func:`firmware_manager.catalog.catalog_path_for` 同一套定位约定：两者同属
    「主控侧配置」，一起备份、一起迁移，用户不用记第二个位置。
    """
    if settings_path is None:
        return Path(DEFAULT_VENDOR_MASK_RELATIVE)
    return Path(settings_path).expanduser().parent / "vendor_mask.yaml"


def _embedded_vendor_mask_text() -> str | None:
    """内置全局脱敏表载荷；**生成物缺失时返回 ``None``**（退回改动前的行为）。

    理由同 :func:`firmware_manager.catalog._embedded_products_text`：生成物可能还不存在，
    那时应当退回"没有这张表"（= 不额外脱敏），而不是让工具起不来。
    """
    try:
        from ._embedded_config import vendor_mask_text
    except ImportError:  # pragma: no cover - 只在生成物缺失的检出里走到
        return None
    return vendor_mask_text()


def load_vendor_mask(path: str | Path, *, allow_embedded: bool = True) -> VendorMaskTable:
    """读全局厂商脱敏表。**哪里都没有返回空表**（不是错误：没这张表就是「不额外脱敏」）。

    读取顺序与配置表**完全同构**：「明文 → 密文 → 内置载荷」（见
    :func:`firmware_manager.config_codec.read_config_text`）。开发机命中仓库里那份明文，
    行为与改动前逐字一致；客户机的交付目录里没有明文，命中内置载荷 —— 这正是本表
    存在的意义所在：**客户读不到它，就不知道哪个厂商被藏起来了**。

    单行写坏只跳过该条并记入 ``problems``；顶层结构不对（不是映射、vendors 不是映射）
    则整表按空处理并报 problem —— 宁可回退到「不洗」（既有行为），也不猜。
    """
    source = Path(path)
    found = read_config_text(
        source,
        embedded=_embedded_vendor_mask_text() if is_own_config(source) else None,
        allow_embedded=allow_embedded,
    )
    if found is None:
        return VendorMaskTable(vendors={}, source=source, problems=())

    problems: list[str] = []
    try:
        data: Any = yaml.safe_load(found.text)
    except yaml.YAMLError as exc:
        return VendorMaskTable(
            vendors={}, source=source, problems=(f"脱敏表解析失败：{exc}",), sealed=found.sealed
        )

    # 空文件 / 只有注释 → 视为「没有全局脱敏需求」，与文件不存在等价。
    if data is None:
        return VendorMaskTable(vendors={}, source=source, problems=(), sealed=found.sealed)
    if not isinstance(data, dict):
        return VendorMaskTable(
            vendors={},
            source=source,
            problems=(f"脱敏表顶层必须是映射（对象），实得 {type(data).__name__}",),
            sealed=found.sealed,
        )

    declared = data.get("version", VENDOR_MASK_VERSION)
    if declared != VENDOR_MASK_VERSION:
        problems.append(
            f"脱敏表 version={declared!r} 与当前支持的 {VENDOR_MASK_VERSION} 不一致，"
            "已按当前版本尽力解析（请核对后手工修正）"
        )

    raw_vendors = data.get("vendors")
    if raw_vendors is None:
        # 没写 vendors 段：允许（= 空表），但提醒一句免得用户以为配了却没生效。
        return VendorMaskTable(
            vendors={}, source=source, problems=tuple(problems), sealed=found.sealed
        )
    if not isinstance(raw_vendors, dict):
        problems.append("vendors 必须是映射（厂商名: 展示名），已忽略整段")
        return VendorMaskTable(
            vendors={}, source=source, problems=tuple(problems), sealed=found.sealed
        )

    vendors: dict[str, str] = {}
    for key, value in raw_vendors.items():
        name = str(key or "").strip().lower()
        if not name:
            problems.append(f"跳过一条厂商名为空的记录：{key!r}")
            continue
        # 展示名三态：``None``（写成 ``sugon:`` / ``sugon: null``）与空串都算「隐藏」；
        # 非空串去掉首尾空白后作中性名。
        vendors[name] = "" if value is None else str(value).strip()

    return VendorMaskTable(
        vendors=vendors, source=source, problems=tuple(problems), sealed=found.sealed
    )
