"""PCI ID → 型号 / 设备类型 目录（"vendor id / device id → models"）。

**这个模块解决的是什么问题**：现场"认不出设备"有两条独立的成因，以前只处理了第一条。

1. 目标机没装厂商 CLI（``storcli64`` / ``sas4ircu`` / ``ps3cli``）→ 连不上卡；
2. **工具装好了、卡也在，但报出来的设备类型/型号是错的** —— 典型形态：
   三模 HBA 9500-8i 被 ``storcli64`` 报成 RAID 卡（``BroadcomRAIDAdapter`` 固定写
   ``device_type=raid``），于是 ``controller_modes: [HBA]`` 的那份 Manifest 永远匹配不上，
   界面表现是"卡看得见、固件仓库里也有，却始终匹配不上、不能升级"。

第二条以前靠"厂商工具输出的卡名"来兜（``Product Name = HBA 9500-8i``），但：

* 目标机的 ``lspci`` 常常**没有 pci.ids 数据库**（最小化安装），只能打出
  ``Class [0107]: Device [1000:00e6]`` —— 没有类名、没有卡名，纯数字 ID；
* 卡名会被 OEM 改写（Dell PERC / 浪潮 / 华为），靠字符串猜类型必然出错。

所以本模块把**固件仓库自己的 ``identity.pci``** 当作权威身份表：
``<vendor>:<device>[:<subvendor>:<subdevice>] → 型号 / 设备类型 / 控制器模式 / Adapter / 工具``。
仓库里那份 Manifest 是"这张卡该怎么管"的唯一声明处（``device_type`` / ``controller_modes`` /
``adapter`` / ``upgrade.tool`` 都在里面），把它当成匹配依据，比从卡名里猜可靠得多。

匹配优先级（逐级收窄，与 PRD §2.2 的 PCI 三级一致）：

1. ``vendor + device + subvendor + subdevice``（最精确）
2. ``vendor + device + subvendor``
3. ``vendor + device``（最宽）

第 3 级是"设备侧没给出子系统证据"时的落点（``lspci -nnD`` 在没装 ``pci.ids`` 的机器上
只打得出 ``[1ff2:20a2]``）。此时同一 ``vendor:device`` 的多个型号在证据上等价，
:meth:`PciCatalog.resolve` 会先认**操作员点名的型号**（``prefer_models``，
来自界面第 2 步所选产品），再退回"表内那条兜底声明"。没有这一步时，兜底声明
（如 ``2230-16i`` 的裸 ``1ff2:20a2``）会把整族卡都认领走 —— 现场那张 2230-18i
因此被显示成 2230-16i。子系统报全时仍是**证据优先**，点名改不动它。

**Manifest 条目永远优先于内置表**：内置表只是"仓库里还没这个型号"时的兜底，
且只填有把握的字段（设备类型 / 厂商 / 系列名），**不猜具体型号**。

中间那一层 ``config/products.yaml`` 的 ``pci_ids`` 支持同一套形态
（``vvvv:dddd[:svvvv[:sdddd]]``，见 :meth:`PciCatalog.from_catalog_file`）：
现场手填了子系统的型号，在 lspci 只读发现时也能按子系统定到具体型号，
而不是只认出"这是张 SAS39xx"。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:  # 仅类型引用，避免 core <-> 顶层模块循环导入
    from .core.models.manifest import FirmwareManifest

__all__ = [
    "BUILTIN_PCI_ENTRIES",
    "VIRTUAL_PCI_VENDOR_IDS",
    "PciCatalog",
    "PciEntry",
    "PciMatch",
    "default_firmware_root",
    "is_virtual_pci_vendor",
    "normalize_pci_id",
]


def default_firmware_root() -> Path | None:
    """在常见位置找固件仓库根（含 ``MANIFESTS.sha256`` 的目录）；找不到返回 ``None``。

    两个候选与 GUI 的默认路径口径一致（``Path.cwd()`` → 源码所在目录），
    这样 CLI 与 GUI 在"用户没显式指定仓库"时用的是同一份 PCI 身份表 ——
    否则同一张卡在 CLI 与界面上可能显示成不同的型号。

    找不到**不报错**：PCI 目录只是"把设备名显示对"的增强，缺了它发现流程照常跑
    （退到内置兜底表）。
    """
    for root in (Path.cwd(), Path(__file__).resolve().parents[1]):
        for candidate in (root / "firmware", root):
            if (candidate / "MANIFESTS.sha256").is_file():
                return candidate
    return None


#: 虚拟化 / 半虚拟化设备的厂商 ID。这些"设备"没有可刷写的固件，
#: 出现在只读 PCI 兜底清单里只会制造噪声（一台 KVM 虚机会因此显示
#: "HBA Virtio SCSI" 这种根本不存在的可升级设备）。
VIRTUAL_PCI_VENDOR_IDS: Final[frozenset[str]] = frozenset(
    {
        "1af4",  # Red Hat / virtio
        "1b36",  # Red Hat / QEMU
        "1234",  # QEMU (Bochs)
        "15ad",  # VMware
        "5853",  # XenSource
        "80ee",  # VirtualBox (innotek)
        "1d0f",  # Amazon
        "1414",  # Microsoft (Hyper-V)
        "1ae0",  # Google
        "0b0b",  # Parallels
    }
)


def is_virtual_pci_vendor(vendor_id: str | None) -> bool:
    """该 PCI 厂商 ID 是否为虚拟化设备（虚拟设备的固件不由本工具管理）。"""
    return normalize_pci_id(vendor_id) in VIRTUAL_PCI_VENDOR_IDS


#: 型号名归一里丢弃的字符：空格、连字符、下划线、点、括号、斜杠。
_MODEL_NOISE: Final[re.Pattern[str]] = re.compile(r"[^0-9a-z]+")


def _norm_model(value: str | None) -> str:
    """型号名归一（``2230-18i`` / ``2230_18I`` / ``linkdata::223018i`` 三者可比）。

    ``vendor::model`` 形态的**产品键**只取后一半 —— 调用方传产品键
    （``ProductModel.key``）或裸型号名都能对上，不必先拆。
    """
    text = str(value or "").strip().lower()
    if "::" in text:
        text = text.rsplit("::", 1)[-1]
    return _MODEL_NOISE.sub("", text)


def normalize_pci_id(raw: str | None) -> str:
    """``0xE6`` / ``E6`` / ``00e6`` → ``00e6``；取不到返回空串。"""
    text = str(raw or "").strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    if not text:
        return ""
    if not all(char in "0123456789abcdef" for char in text):
        return ""
    return text.zfill(4)[-4:]


def _split_pci_id(raw: str) -> tuple[str, str, str | None, str | None]:
    """``vvvv:dddd[:svvvv[:sdddd]]`` → ``(vendor, device, subvendor|None, subdevice|None)``。

    每段走 :func:`normalize_pci_id`；取不到的段返回空串 / ``None``。
    缺位一律归一成 ``None`` 而非空串，与 :class:`PciEntry` 的字段语义一致。
    """
    parts = str(raw or "").split(":")
    vendor = normalize_pci_id(parts[0]) if parts else ""
    device = normalize_pci_id(parts[1]) if len(parts) > 1 else ""
    subvendor = (normalize_pci_id(parts[2]) or None) if len(parts) > 2 else None
    subdevice = (normalize_pci_id(parts[3]) or None) if len(parts) > 3 else None
    return vendor, device, subvendor, subdevice


@dataclass(frozen=True)
class PciEntry:
    """一条 PCI 身份记录。**字段可缺**：缺的字段不会被用来覆盖发现结果。"""

    vendor_id: str
    device_id: str
    subvendor_id: str | None = None
    subdevice_id: str | None = None
    #: 型号（Manifest 的 ``identity.models[0]``）；内置表刻意留空 —— 不猜型号。
    model: str | None = None
    #: 系列名（如 "SAS38xx 三模"），仅在内置表里给，用于"没有型号时的可读占位"。
    family: str | None = None
    #: 厂商规范名（broadcom / intel / Linkdata …）
    vendor: str | None = None
    #: ``raid`` / ``hba`` / ``nic`` / ``ib``
    device_type: str | None = None
    #: 控制器模式（``RAID`` / ``IT`` / ``HBA``）
    controller_modes: tuple[str, ...] = ()
    #: 管理该型号的 Adapter 类名
    adapter: str | None = None
    #: 升级工具名（Manifest 的 ``upgrade.tool``）
    tool: str | None = None
    manifest_id: str | None = None
    #: ``manifest``（固件包自带声明，最权威）| ``products``（型号表里的 pci_ids，
    #: 本来就是从 Manifest 回填的）| ``builtin``（内置兜底表，仅供参考）
    source: str = "manifest"

    def specificity(self) -> int:
        """匹配精度：子系统信息越全越精确（4 > 3 > 2）。"""
        score = 2
        if self.subvendor_id:
            score += 1
        if self.subdevice_id:
            score += 1
        return score

    def display_model(self) -> str | None:
        """可读的型号：优先真型号，其次系列名（内置表兜底）。"""
        return self.model or self.family


@dataclass(frozen=True)
class PciMatch:
    """一次成功解析的结果。``level`` 说明是凭哪一级命中的（排障用）。"""

    entry: PciEntry
    level: str
    #: 这条结论是靠**操作员点名的型号**（``prefer_models``）择优得到的，不是靠子系统证据。
    #: 单独一个标志而不是折进 ``level``：``level`` 描述的是"证据到哪一级"，
    #: 而择优不是证据 —— 混在一起会让排障时看不出"这台机器其实没读出子系统"。
    preferred: bool = False

    @property
    def is_authoritative(self) -> bool:
        """是否来自"现场声明"（固件仓库 Manifest / 型号表）而非内置兜底表。"""
        return self.entry.source in {"manifest", "products"}


class PciCatalog:
    """PCI 身份目录。构造后**不可变**；``resolve()`` 是唯一查询入口。"""

    def __init__(self, entries: Iterable[PciEntry] = ()) -> None:
        #: 顺序即优先级（前面的优先），因此 ``manifest 条目 + 内置条目`` 直接拼接即可。
        self._entries: tuple[PciEntry, ...] = tuple(entries)
        index: dict[tuple[str, str], list[PciEntry]] = {}
        for entry in self._entries:
            index.setdefault((entry.vendor_id, entry.device_id), []).append(entry)
        self._index = {key: tuple(value) for key, value in index.items()}

    def __len__(self) -> int:
        return len(self._entries)

    def __bool__(self) -> bool:
        return bool(self._entries)

    @property
    def entries(self) -> tuple[PciEntry, ...]:
        return self._entries

    # ---- 构造 ----
    @classmethod
    def from_manifests(cls, manifests: Iterable[FirmwareManifest]) -> PciCatalog:
        """从固件仓库的 Manifest 构建（``identity.pci`` 是权威身份声明）。"""
        entries: list[PciEntry] = []
        for manifest in manifests:
            identity = manifest.identity
            model = identity.models[0] if identity.models else None
            modes = tuple(str(getattr(mode, "value", mode)) for mode in identity.controller_modes)
            device_type = str(getattr(manifest.device_type, "value", manifest.device_type))
            tool = getattr(getattr(manifest, "upgrade", None), "tool", None)
            for pci in identity.pci:
                entries.append(
                    PciEntry(
                        vendor_id=normalize_pci_id(pci.vendor),
                        device_id=normalize_pci_id(pci.device),
                        subvendor_id=normalize_pci_id(pci.subvendor) or None,
                        subdevice_id=normalize_pci_id(pci.subdevice) or None,
                        model=model,
                        vendor=str(manifest.vendor),
                        device_type=device_type,
                        controller_modes=modes,
                        adapter=str(manifest.adapter),
                        tool=str(tool) if tool else None,
                        manifest_id=str(manifest.id),
                        source="manifest",
                    )
                )
        return cls(entries)

    @classmethod
    def builtin(cls) -> PciCatalog:
        """内置兜底表（仓库里没有该型号时使用，只填有把握的字段）。"""
        return cls(BUILTIN_PCI_ENTRIES)

    @classmethod
    def from_catalog_file(cls, path) -> PciCatalog:
        """从 ``config/products.yaml`` 构建（型号表里手填 / 自动回填的 ``pci_ids``）。

        优先级低于 Manifest：型号表是**派生视图**（``pci_ids`` 本来就是从 Manifest
        回填进去的），两者冲突时以固件包自带的声明为准。但比内置表权威 ——
        现场手填过的 ID 是他们确认过的。

        ``pci_ids`` 的每一项可以是 ``vvvv:dddd``，也可以带子系统
        （``vvvv:dddd:svvvv[:sdddd]``）—— 带子系统的那条会填进
        :attr:`PciEntry.subvendor_id` / ``subdevice_id``，于是 :meth:`resolve` 的
        "逐级收窄"多出两级可用的区分力（同 ``vendor:device`` 不同板卡的型号靠它分开）。

        读不到 / 内容非法一律返回空目录，不抛错：这张表只是"把设备名显示对"的增强，
        不该因为一个可选文件让发现流程失败。

        **``enabled: false`` 的行不进来**：停用等于"本轮不归这张表管"，而 PCI 目录是把
        硬件身份反查成型号、再喂给后续匹配的入口。不排除它，一张已停用的卡仍会被
        命名成那个型号并拿到目标版本 —— 与"停用"的语义直接矛盾（产品下拉、设备→产品
        反查也同一口径，见 :meth:`ProductCatalog.find_device_product`）。
        """
        if path is None:
            return cls(())
        try:
            from .catalog import load_catalog

            products = load_catalog(path)
        except Exception:
            return cls(())
        entries: list[PciEntry] = []
        for product in products or ():
            # ``getattr(..., True)``：旧表反序列化 / 测试里的假产品对象可能没这个字段，
            # 缺失当启用处理（fail-open），与 :func:`_read_enabled` 同一方向。
            if not getattr(product, "enabled", True):
                continue
            for raw in getattr(product, "pci_ids", ()) or ():
                vendor_id, device_id, subvendor_id, subdevice_id = _split_pci_id(str(raw))
                if not vendor_id or not device_id:
                    continue
                entries.append(
                    PciEntry(
                        vendor_id=vendor_id,
                        device_id=device_id,
                        subvendor_id=subvendor_id,
                        subdevice_id=subdevice_id,
                        model=str(getattr(product, "model", "") or "") or None,
                        vendor=str(getattr(product, "vendor", "") or "") or None,
                        device_type=str(getattr(product, "device_type", "") or "") or None,
                        adapter=str(getattr(product, "adapter", "") or "") or None,
                        tool=str(getattr(product, "tool", "") or "") or None,
                        source="products",
                    )
                )
        return cls(entries)

    @classmethod
    def from_repository(cls, root, *, settings=None, catalog_path=None) -> PciCatalog:
        """从固件仓库根目录构建；**仓库读不了也不抛错**，退回内置表。

        优先级：``manifest``（固件包自带声明）→ ``products.yaml`` 的 ``pci_ids``
        → 内置兜底表。

        刻意容错：这个目录只用于"把设备名显示对"，仓库损坏时发现流程仍应能跑完
        （真正的仓库完整性判定在加载固件时 fail-closed，不在这里重复）。

        ``catalog_path`` 缺省时按约定推导 ``<仓库根>/../config/products.yaml``
        （仓库根是 ``firmware/``，配置表在 ``config/``）。
        """
        builtin = cls.builtin()
        if root is None:
            return builtin
        try:
            from .firmware_repo.repository import FirmwareRepository

            manifests = FirmwareRepository(root, settings=settings).load_all()
        except Exception:
            manifests = ()
        if catalog_path is None:
            # **明文不存在也要把这个路径传下去**：客户版交付目录里没有
            # ``config/products.yaml``，靠 :func:`firmware_manager.catalog.load_catalog`
            # 回退到内置载荷。以前这里 ``is_file()`` 为假就传 None，等于让客户机的
            # PCI 身份（型号名 / device_type）静默少一层 —— 症状是"设备名显示不出来"，
            # 却不会有任何报错。
            catalog_path = Path(str(root)).parent / "config" / "products.yaml"
        return (
            cls.from_manifests(manifests)
            .merged(cls.from_catalog_file(catalog_path))
            .merged(builtin)
        )

    def merged(self, other: PciCatalog) -> PciCatalog:
        """合并（``self`` 优先）。用于"仓库条目优先于内置条目"。"""
        return PciCatalog((*self._entries, *other.entries))

    # ---- 查询 ----
    def resolve(
        self,
        vendor_id: str | None,
        device_id: str | None,
        *,
        subvendor_id: str | None = None,
        subdevice_id: str | None = None,
        prefer_models: Iterable[str] | None = None,
    ) -> PciMatch | None:
        """按 PCI ID 反查身份；取不到返回 ``None``（**不猜**）。

        逐级收窄：子系统全匹配 → 只匹配 subvendor → 只匹配 vendor+device。
        同级别多个候选时取**先注册的**（Manifest 在前，内置表在后）。

        ``prefer_models`` 是**操作员点名过的型号**（``products.yaml`` 的 ``model``，
        或产品键 ``vendor::model``），只在一处生效：**设备侧给不出能定到型号的证据**时
        （老 lspci 退回 ``-nnD`` 时只打 ``[1ff2:20a2]``，第三、四段根本没有；
        或者只报了个子系统厂商）。此时同一 ``vendor:device`` 的几个型号
        在证据上完全等价，谁都不比谁更有资格 —— 于是优先给操作员点名的那一个，
        而不是让表里那条"兜底声明"（不带子系统的那种）把整族卡都认领走。

        ⚠️ 自 2026-09-29 起只读探测改用 ``lspci -nnDvmm``，**正常情况下子系统是读得到的**，
        型号由证据定（``level == "vendor+device+subsystem"``），点名基本不再参与。

        **择优永远压不过证据**：设备把子系统报全了、且与某条声明对上时，那一支
        在本方法开头就直接返回（点名改不动它）；与所报值**确定冲突**的候选也不会
        因为被点名而捡回来 —— 那是"声明说不是这张卡"，让点名覆盖硬件事实等于错刷。

        **设备报全了子系统却一条都对不上 → 返回 ``None``**（不猜）：既不走点名，
        也不拿 ``candidates[0]`` 兜底。现场 ``0000:41:00.0``（子系统 ``1ff2:20a2``）
        曾被兜底成 2230-18i，那是拿一个假型号去喂后续的计划与刷写。
        """
        vendor = normalize_pci_id(vendor_id)
        device = normalize_pci_id(device_id)
        if not vendor or not device:
            return None
        candidates = self._index.get((vendor, device))
        if not candidates:
            return None
        sub_vendor = normalize_pci_id(subvendor_id)
        sub_device = normalize_pci_id(subdevice_id)
        wanted = {_norm_model(item) for item in (prefer_models or ()) if _norm_model(item)}

        if sub_vendor and sub_device:
            for entry in candidates:
                if entry.subvendor_id == sub_vendor and entry.subdevice_id == sub_device:
                    return PciMatch(entry, "vendor+device+subsystem")
        # 证据不足以定到"是哪一个型号"（子系统没报全，或报的那半截谁都没声明）：
        # 先让操作员点名的型号说话（见 docstring）—— 这一步必须在下面的兜底口径之前，
        # 否则任何一条"不带子系统的兜底声明"都会抢在它前面把卡认领走。
        chosen = self._preferred(candidates, wanted, sub_vendor, sub_device)
        if chosen is not None:
            level = "vendor+device"
            if sub_vendor and chosen.subvendor_id == sub_vendor:
                # 设备报出的那一半子系统厂商确实对上了：如实记成 subvendor 这一级。
                level = "vendor+device+subvendor"
            return PciMatch(chosen, level, preferred=True)
        # 没点名（或点名的型号不在候选里 / 与所报值冲突）→ 退回原有的逐级收窄口径。
        if sub_vendor:
            for entry in candidates:
                if entry.subvendor_id == sub_vendor and entry.subdevice_id is None:
                    return PciMatch(entry, "vendor+device+subvendor")
        for entry in candidates:
            if entry.subvendor_id is None and entry.subdevice_id is None:
                return PciMatch(entry, "vendor+device")
        # 走到这里，说明"精确匹配 / 只对上子系统厂商 / 裸兜底条目 / 点名择优"四条路
        # 都没有结论。分两种情形收尾：
        if sub_vendor and sub_device:
            # 设备把子系统**报全了**，却与表里每一条声明都冲突 → 它**不是**表里的任何型号。
            # 旧实现在这里用 ``candidates[0]`` 兜底，等于把"对不上"悄悄说成"它是候选里的
            # 第一个具体型号"。现场（2026-09-29，srv-003 的 ``0000:41:00.0``）：
            # 设备子系统是 ``1ff2:20a2``，而 2230-* 全族声明的是 ``1ff2:0a2x`` ——
            # 它仍被命名成 **2230-18i**（因为 Manifest 那条排在候选首位），
            # 用户照着这个假名去刷就是错刷。如实返回 ``None``：
            # 调用方退到"显示 PCI ID、不编卡名"，GUI 侧则按"不属于所选产品"处理。
            return None
        # 设备没报、或只报了半截子系统：信息不足即退化，按"同一 device ID 的家族"
        # 给结论 —— 同一颗芯片的不同 OEM 板卡，设备类型与工作模式是一致的。
        return PciMatch(candidates[0], "vendor+device(family)")

    @staticmethod
    def _preferred(
        candidates: tuple[PciEntry, ...],
        wanted: set[str],
        sub_vendor: str,
        sub_device: str,
    ) -> PciEntry | None:
        """在候选里挑**操作员点名过、且与设备所报 ID 不冲突**的那一个（没有则 ``None``）。

        冲突的判据与 :meth:`~firmware_manager.catalog.ProductModel.pci_match_level`
        判 0 的那条一致：只要某条声明写过子系统，而设备**报了**的值与它不同，
        这张卡就不是该型号 —— 这时点名也不认领（宁可显示成别族，也不指鹿为马）。
        设备没报的那一段不参与比较（信息不足即退化，与配置表侧的规则相同）。
        """
        if not wanted:
            return None
        for entry in candidates:
            if _norm_model(entry.model) not in wanted:
                continue
            if entry.subvendor_id is not None and sub_vendor and entry.subvendor_id != sub_vendor:
                continue
            if entry.subdevice_id is not None and sub_device and entry.subdevice_id != sub_device:
                continue
            return entry
        return None


#: 内置兜底表：**只收录高把握度条目**（芯片家族与设备类型来自 Broadcom / Intel 公开
#: 的 PCI ID 归属），刻意**不写具体型号** —— 同一颗芯片会做成 8i/16i/24i 多种板卡，
#: 凭 ID 猜型号只会猜错。型号的权威来源是固件仓库 Manifest 的 ``identity.models``。
BUILTIN_PCI_ENTRIES: Final[tuple[PciEntry, ...]] = (
    # ---- Broadcom / LSI（1000）----
    PciEntry("1000", "005b", vendor="Broadcom", device_type="hba", family="SAS2116（SAS2 6Gb/s）"),
    PciEntry("1000", "0073", vendor="Broadcom", device_type="hba", family="SAS2008（SAS2 6Gb/s）"),
    PciEntry("1000", "005d", vendor="Broadcom", device_type="raid", family="SAS2208（MegaRAID）"),
    PciEntry("1000", "005f", vendor="Broadcom", device_type="raid", family="SAS2208（MegaRAID）"),
    PciEntry("1000", "0060", vendor="Broadcom", device_type="raid", family="SAS2108（MegaRAID）"),
    PciEntry(
        "1000", "0016", vendor="Broadcom", device_type="raid", family="SAS3508（三模 MegaRAID）"
    ),
    PciEntry("1000", "00e2", vendor="Broadcom", device_type="hba", family="SAS38xx（三模 HBA）"),
    PciEntry("1000", "00e6", vendor="Broadcom", device_type="hba", family="SAS38xx（三模 HBA）"),
    PciEntry("1000", "00e7", vendor="Broadcom", device_type="hba", family="SAS38xx（三模 HBA）"),
    PciEntry("1000", "00e8", vendor="Broadcom", device_type="hba", family="SAS38xx（三模 HBA）"),
    PciEntry(
        "1000", "10e2", vendor="Broadcom", device_type="raid", family="SAS39xx（三模 MegaRAID）"
    ),
    PciEntry(
        "1000", "10e0", vendor="Broadcom", device_type="raid", family="SAS39xx（三模 MegaRAID）"
    ),
    # ---- Intel（8086）----
    PciEntry("8086", "1572", vendor="Intel", device_type="nic", family="X710（10GbE）"),
    PciEntry("8086", "1583", vendor="Intel", device_type="nic", family="X550（10GbE）"),
    PciEntry("8086", "10fb", vendor="Intel", device_type="nic", family="82599（10GbE）"),
)
