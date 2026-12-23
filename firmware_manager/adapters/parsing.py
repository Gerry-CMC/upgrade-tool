"""厂商工具输出 → 标准字段的**共享解析工具**（PRD §9，决策 D1：解析只许在 ``adapters/`` 内）。

为什么单独成文件：三个 Adapter（``storcli64`` / ``ps3cli`` / ``sas4ircu``）都要从"厂商 CLI 的
key=value 文本"里取同一批字段（BDF / 厂商 / 型号 / 固件版本）。原先各家各写一套正则，
于是同一种硬件在不同工具下读出不同的结果 —— 现场反馈的"BDF 不对 / 厂商型号不对 /
当前版本不对"，根因就在这三处口径不一致。

统一后的三条口径：

* **BDF**：同时接受 ``dddd:bb:dd.f``（``lspci`` 形态）与 ``dddd:bb:dd:f``
  （``storcli64``/``sas4ircu`` 的 ``PCI Address`` 字段，四段全冒号）；两者都规范化成
  ``dddd:bb:dd.f``。取不到的兜底是"按 ``Bus`` / ``Device`` / ``Function`` 十进制字段组装"
  （``sas4ircu DISPLAY`` 就是这种形态，它压根不打印点分 BDF）。
* **厂商 / 型号**：从 ``Product Name`` 等字段**如实推断**，不再无条件硬编码成工具厂商。
  一张 Dell PERC 卡被写成 "Broadcom" 属于明显的错报。
* **版本**：按字段优先级取，并显式排除 ``CLI`` / ``BIOS`` / ``NVDATA`` / ``Driver`` 等
  **非运行固件**版本 —— 把 storcli 自身的 ``CLI Version`` 当成卡的固件版本是最常见的错抓。

**不猜测原则**：任何一步取不到就返回 ``None``，由 Core 判 ``VERSION_UNPARSABLE`` /
身份缺失，绝不填假值（§10.2 R36）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from ..identity import normalize_pci_address

__all__ = [
    "BDF_AT_LINE_START_RE",
    "CONTROLLER_HEADER_RE",
    "LSPCI_PRESENCE_COMMAND",
    "PCI_ADDRESS_ANY_RE",
    "bdf_matches",
    "controller_block_of_index",
    "controller_binding_of_pci",
    "controller_index_of_pci",
    "find_firmware_version",
    "find_first",
    "find_pci_address",
    "find_pci_ids",
    "find_serial",
    "infer_vendor_model",
    "lspci_presence_command",
    "normalize_or_none",
    "parse_lspci_mm",
    "parse_lspci_nn",
    "register_catalog_vendors",
    "split_controller_blocks",
]

#: 文本里"长得像 BDF"的串。``[.:]`` 是刻意的：两种分隔符现场都有真机在打。
PCI_ADDRESS_ANY_RE: Final[re.Pattern[str]] = re.compile(
    r"\b([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}[.:][0-7])\b"
)

#: ``0000:3b:00.0`` 形态（``lspci -nnD`` 行首），用于"设备是否还在总线上"的严格比对。
BDF_AT_LINE_START_RE: Final[re.Pattern[str]] = re.compile(
    r"^([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}[.:][0-7])"
)

#: 存在性探测（``probe_pci_presence``）的**基线**命令：只读、不带 ``-v``。
#: 单设备筛选见 :func:`lspci_presence_command`。
LSPCI_PRESENCE_COMMAND: Final[str] = "lspci -nnD"


def lspci_presence_command(pci_address: str | None) -> str:
    """``lspci -nnD`` 的**单设备**变体：``lspci -nnD -s 0000:41:00.0``。

    现场反馈（2026-10-14）：刷写前校验 / 刷写后存在性探测每次下发都 dump 一遍**整机**
    ``lspci -nnD``，一台插满卡的机器上百行，而本次要判的只有"目标 BDF 还在不在"。
    ``-s`` 是 pciutils 的槽位选择器（比 ``-mm`` 老得多，能跑 ``-nnD`` 的机器都有），
    **只筛显示、不改总线扫描**；``lspci`` 的退出码只反映"命令本身有没有出错"
    （``lspci.c``：``return (seen_errors ? 2 : 0)``），选不中任何设备时输出为空、退出码仍为 0 ——
    于是"输出里有没有目标 BDF 行"与改前扫全量输出**逐字等价**，只是日志短了。

    BDF 缺失 / 非法时退回**整机**命令，宁可与改前逐字一致，也不拿畸形地址去筛：
    ``-s`` 解析失败会让 ``lspci`` 直接退出 1，而调用方把"命令失败"保守判成"设备仍在"，
    那会掩盖真实的掉卡。
    """
    bdf = normalize_or_none(pci_address or "")
    if bdf is None:
        return LSPCI_PRESENCE_COMMAND
    return f"{LSPCI_PRESENCE_COMMAND} -s {bdf}"


#: ``PCI Address = ...`` / ``PCI Address : ...`` 两种分隔符都要收（storcli 用 ``=``，sas4ircu 用 ``:``）。
_PCI_FIELD_RE: Final[re.Pattern[str]] = re.compile(
    r"PCI\s*Address\s*[=:]\s*([0-9a-fA-F:.]+)", re.IGNORECASE
)

#: 十进制总线号三件套（``sas4ircu DISPLAY`` 的 ``Bus`` / ``Device`` / ``Function``）。
#: ``MULTILINE`` 是必需的：这三个字段各占一行，少了它 ``^`` 只锚整个文本开头。
_BUS_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*Bus(?:\s*Number)?\s*[=:]\s*(\d+)\s*$", re.IGNORECASE | re.MULTILINE
)
_DEVICE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*Device(?:\s*Number)?\s*[=:]\s*(\d+)\s*$", re.IGNORECASE | re.MULTILINE
)
_FUNCTION_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*Function(?:\s*Number)?\s*[=:]\s*(\d+)\s*$", re.IGNORECASE | re.MULTILINE
)
_DOMAIN_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:Segment|Domain|PCI\s*Segment)\s*[=:]\s*(\d+)\s*$", re.IGNORECASE | re.MULTILINE
)

#: 版本行：``字段名 = 值`` / ``字段名 : 值``。字段名限制在 40 字符内，避免把
#: 一整句说明文字当字段名吞进来。
_VERSION_ROW_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*([A-Za-z][\w ()/.-]{0,39}?)\s*[=:]\s*(\S+)\s*$"
)

#: 这些字段虽然带 ``Version`` 字样，但**不是卡的当前运行固件版本**，必须排除。
#: 漏掉这条会让 storcli 把自己的 ``CLI Version`` 报成固件版本（现场最典型的错抓）。
_IGNORED_VERSION_FIELDS: Final[re.Pattern[str]] = re.compile(
    r"\b(CLI|BIOS|NVDATA|NVRAM|Driver|UEFI|Preboot|Pre-boot|Bootloader|Boot\s*Block|"
    r"PSOC|BT|SBR|WebBIOS|Web\s*BIOS|Tool|Utility|Utility\s*Version|OpROM|Option\s*ROM)\b",
    re.IGNORECASE,
)

#: 版本字段优先级（先命中先取）。``FW Package Version`` 是 storcli 的标准字段，
#: ``Firmware Version`` 是 sas4ircu 的；两者都列上才不至于换个工具就抓不到。
_FW_FIELD_PRIORITY: Final[tuple[str, ...]] = (
    r"FW\s*Package\s*Version",
    r"Firmware\s*Package\s*Version",
    r"Package\s*Version",
    r"FW\s*Version",
    r"Firmware\s*Version",
)

#: 版本值形态：以数字开头，后续只含数字/字母/点/下划线/连字符（``24.15.0-0051``）。
_VERSION_VALUE_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9][0-9A-Za-z._-]*$")

#: 厂商词 → 规范厂商名。**顺序敏感**：``hpe`` 要先于 ``hp``，否则 "HPE" 会被 "hp" 吃掉。
#: AVAGO / LSI 是 Broadcom 收购前的品牌，现场大量在役，统一归到 Broadcom。
#:
#: 这是**手写基座**：读产品表时 :func:`register_catalog_vendors` 会把 ``vendor`` 列
#: （ZKTL / Sugon …）按长度倒序追加到后面；运行时用 :data:`_VENDOR_TOKENS`。
_BASE_VENDOR_TOKENS: Final[tuple[tuple[str, str], ...]] = (
    ("thinksystem", "Lenovo"),
    ("lenovo", "Lenovo"),
    ("inspur", "Inspur"),
    ("huawei", "Huawei"),
    ("h3c", "H3C"),
    ("hpe", "HPE"),
    ("dell", "Dell"),
    ("perc", "Dell"),
    ("poweredge", "Dell"),
    ("ibm", "IBM"),
    ("avag", "Broadcom"),
    ("lsi", "Broadcom"),
    ("megaraid", "Broadcom"),
    ("broadcom", "Broadcom"),
    ("adaptec", "Microchip"),
    ("pmc", "Microchip"),
    ("microchip", "Microchip"),
    ("areca", "Areca"),
    ("marvell", "Marvell"),
    ("intel", "Intel"),
    ("samsung", "Samsung"),
    # Stars 与 Linkdata 共用 ps3cli，其 "Product Name = StarsHBA 2120-16i" 里没有
    # linkdata 字样 —— 不登记这一条就会回落到工具厂商，被错报成 Linkdata（见
    # LinkdataRAIDAdapter._parse_controller_block 的 default_vendor）。
    ("stars", "Stars"),
    ("linkdata", "Linkdata"),
)

#: 型号名里要剥掉的厂商前缀（手写基座，读产品表时同样会自动追加）。
#: ``MegaRAID`` **不在**其中 —— 它是产品系列名，剥掉会把 "MegaRAID 9560-16i"
#: 变成 "9560-16i"，反而丢了可辨认的信息。
_BASE_STRIPPABLE_PREFIXES: Final[tuple[str, ...]] = (
    "avago technologies",
    "avago",
    "broadcom corp",
    "broadcom",
    "lsi logic",
    "lsi",
    "dell",
    "perc",
    "poweredge",
    "ibm",
    "thinksystem",
    "lenovo",
    "inspur",
    "huawei",
    "h3c",
    "hpe",
    "hp",
    "microchip",
    "adaptec",
    "areca",
    "marvell",
    "intel",
    "samsung",
    # "starshba" 必须排在 "stars" 之前：后者先命中会把型号削成 "HBA 2120-16i"。
    "starshba",
    "stars",
    "linkdata",
)

#: 运行时词表 = 手写基座 + 产品表的 vendor 列（见 :func:`register_catalog_vendors`）。
#: **刻意不加 ``Final``**：读表时整体换成一个新元组 —— 换而不是原地改，别的线程
#: 任何时刻读到的都是一份完整词表。
_VENDOR_TOKENS: tuple[tuple[str, str], ...] = _BASE_VENDOR_TOKENS
_STRIPPABLE_PREFIXES: tuple[str, ...] = _BASE_STRIPPABLE_PREFIXES

#: 型号字段名候选（storcli 用 ``Product Name`` / ``Model``，sas4ircu 用 ``Controller Type`` /
#: ``Chip``）。顺序即优先级：越靠前越"像型号名"，``Board Name`` 只作最后兜底。
#: ``Model`` 是 ``storcli64 ... show all`` 的字段名（``Model = HBA 9500-8i``）——
#: 少了它，用 ``show all`` 采集时型号恒为空，界面那一列就只剩个 "-"。
_PRODUCT_FIELDS: Final[tuple[str, ...]] = (
    r"Product\s*Name",
    r"Product\s*Model",
    r"Model\s*Name",
    r"Model",
    r"Controller\s*Type",
    r"Controller\s*Model",
    r"Chip(?:set)?",
    r"Board\s*Name",
)


def _clean(value: str | None) -> str | None:
    """去空白与行尾噪声；空串一律归一成 ``None``（避免下游写进空字符串）。"""
    if not value:
        return None
    text = re.sub(r"\s+", " ", value.strip())
    return text or None


def _field(text: str, pattern: str) -> str | None:
    """取 ``字段名 = 值`` / ``字段名 : 值`` 的首个命中值。"""
    match = re.search(
        rf"^\s*{pattern}\s*[=:]\s*(.+?)\s*$", text or "", re.IGNORECASE | re.MULTILINE
    )
    return _clean(match.group(1)) if match else None


def find_pci_address(text: str) -> str | None:
    """从厂商工具文本里取规范化 BDF；取不到返回 ``None``（不猜、不拿 c0 兜底）。

    三级兜底，命中即返回：

    1. ``PCI Address = ...`` 显式字段（storcli / ps3cli / 部分 sas4ircu）；
    2. ``Bus`` / ``Device`` / ``Function`` 三个**十进制**字段组装（sas4ircu DISPLAY）；
    3. 文本里第一个长得像 BDF 的串（自由文本兜底）。
    """
    match = _PCI_FIELD_RE.search(text or "")
    if match:
        normalized = normalize_or_none(match.group(1))
        if normalized:
            return normalized
    assembled = _bdf_from_bus_fields(text)
    if assembled:
        return assembled
    found = PCI_ADDRESS_ANY_RE.search(text or "")
    if found:
        return normalize_or_none(found.group(1))
    return None


def normalize_or_none(raw: str) -> str | None:
    """``normalize_pci_address`` 的"不抛异常"版本：非法 BDF 返回 ``None``。

    解析厂商输出时到处要用（取到的串未必合法），逐处 try/except 会把代码淹掉。
    """
    try:
        return normalize_pci_address(raw)
    except ValueError:
        return None


def _bdf_from_bus_fields(text: str) -> str | None:
    """``Bus=59 / Device=0 / Function=0``（十进制）→ ``0000:3b:00.0``。

    ``sas4ircu DISPLAY`` 只给这三个十进制字段，不给点分 BDF；不组装这一档，
    HBA 的 ``pci_address`` 就恒为空，设备身份只能退化到序列号。
    """
    bus = _decimal_field(text, _BUS_RE)
    device = _decimal_field(text, _DEVICE_RE)
    function = _decimal_field(text, _FUNCTION_RE)
    if bus is None or device is None or function is None:
        return None
    if bus > 0xFF or device > 0x1F or function > 0x7:
        return None  # 超出 PCI 拓扑取值范围，判为误匹配
    domain = _decimal_field(text, _DOMAIN_RE) or 0
    if domain > 0xFFFF:
        domain = 0
    return f"{domain:04x}:{bus:02x}:{device:02x}.{function}"


def _decimal_field(text: str, pattern: re.Pattern[str]) -> int | None:
    match = pattern.search(text or "")
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:  # pragma: no cover - 正则已保证是数字
        return None


# ======================================================================
# cIndex 反查（BDF → 控制器编号）
#
# **所有产品线共用这一套**（决策 D1 的落地：厂商差异只体现在命令上，不体现在
# 身份解析上）。此前 Broadcom HBA 侧单独留了一份"裸字符串比对"的实现，
# 而 storcli 打的是 ``PCI Address = 00:41:00:00``（2 位一段、末段冒号），
# 裸比对恒不命中 → 刷写前的 cIndex 复校必然失败 → **一次也没刷成**
# （现场 JOB-20260924T112437：23 秒结束、日志里根本没有 flash 命令）。
# ======================================================================

#: ``Controller = N`` 块头。storcli / ps3cli 的 ``/call show all`` 用它对每张卡分段。
#: ⚠️ 不能"见到就新起一块"：同一张卡先有**命令级表头**、``Basics`` 段里再出现一次，
#: 见 :func:`split_controller_blocks`。
CONTROLLER_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"^\s*Controller\s*=\s*(\d+)\s*$")


def find_first(text: str, pattern: str) -> str | None:
    """取 ``pattern`` 的 ``group(1)`` 首个命中（大小写不敏感、``MULTILINE``）。"""
    match = re.search(pattern, text or "", re.IGNORECASE | re.MULTILINE)
    return match.group(1) if match else None


def split_controller_blocks(text: str) -> list[str]:
    """按 ``Controller = N`` 把 ``/call show all`` 输出切成**逐控制器**块，同索引合并。

    ⚠️ 不能"见到 ``Controller = N`` 就新起一块"：``storcli64`` / ``ps3cli`` 的
    ``/call show all`` 输出里，每张卡都会先出现**命令级表头**
    （``Controller = 0`` / ``Status = Success`` / ``Description = None``），
    随后 ``Basics :`` 段里再出现一次 ``Controller = 0``。naive 切法会把同一张卡切成
    "表头块 + 正文块"，而表头块里没有任何身份字段（无 PCI / 序列号 / 板卡 ID）
    → 产出一条派生不出 ``device_id`` 的设备 → 引擎对身份缺失是 fail-fast，
    **整次扫描直接失败**。

    同索引合并同时解决两种情况：表头块与正文块合二为一；多控制器时各卡互不干扰。
    """
    order: list[int] = []
    merged: dict[int, list[str]] = {}
    current: int | None = None
    for line in (text or "").splitlines():
        header = CONTROLLER_HEADER_RE.match(line)
        if header:
            current = int(header.group(1))
            if current not in merged:
                order.append(current)
                merged[current] = []
        if current is not None:
            merged[current].append(line)
    return ["\n".join(merged[index]) for index in order if merged[index]]


def bdf_matches(raw: str, target: str) -> bool:
    """两侧都归一化后比对 BDF —— 厂商工具怎么打都能对上。

    现场实测的形态（:func:`normalize_pci_address` 全部认）：

    * ``0000:3b:00.0`` —— ``lspci`` / 多数工具；
    * ``0000:3b:00:0`` —— storcli 旧版四段全冒号；
    * ``00:41:00:00`` —— ``storcli64 /call show all`` 的 ``PCI Address``（每段 2 位）；
    * ``41:00.0`` —— 三段短形态（无 domain）。

    任一侧归一化失败即判不匹配（**绝不**退回字符串相等：那正是"少一个 0 就找不到卡"
    的来源，而找不到卡在刷写前复校里等于阻断整个任务）。
    """
    left = normalize_or_none(raw or "")
    right = normalize_or_none(target or "")
    return left is not None and left == right


def controller_index_of_pci(text: str, pci_address: str) -> int | None:
    """逐控制器块定位持有该 BDF 的控制器编号；定位不到返回 ``None``（禁止用 0 兜底）。

    按块比对而不是"全文找那个串"：多控制器机器上同一份输出里有多个 BDF，
    不切块就无法确定归属。同一台机器上既有 ``00:42:00:00`` 的 RAID 卡、
    又有 ``00:41:00:00`` 的 HBA 是常态（现场 srv-001 就是）。
    """
    target = normalize_or_none(pci_address or "")
    if target is None:
        return None
    for block in split_controller_blocks(text):
        index = find_first(block, r"Controller\s*=\s*(\d+)")
        if index is None:
            continue
        found = find_pci_address(block)
        if found is not None and found.lower() == target:
            return int(index)
    return None


def controller_block_of_index(text: str, index: int) -> str | None:
    """取**该控制器编号**对应的输出块（同索引合并后的完整块）。

    "按块取 BDF"是 :func:`controller_index_of_pci` 的**逆查**，两者必须同源：
    一台机器上 c0/c1/c2 分属不同型号的卡（现场 srv-001 就是 c0 = MegaRAID 9560-8i、
    c1 = HBA 9500-8i），"全文找第一个像 BDF 的串"会把所有控制器都填成 c0 那张卡的
    BDF —— 于是几张卡的 ``device_id`` 完全相同，去重后只剩一条，
    而真正被刷的可能是另一张卡（§8 R1 明令禁止的那类静默错刷）。

    认不出该编号返回 ``None``（不猜、不退回第一个块）。
    """
    for block in split_controller_blocks(text):
        found = find_first(block, r"Controller\s*=\s*(\d+)")
        if found is not None and int(found) == index:
            return block
    return None


def controller_binding_of_pci(
    text: str, pci_address: str, *, prefix: str = "c"
) -> dict[str, str] | None:
    """``BDF → {controller_index, pci_address, model, serial}`` 的完整绑定证据。

    "产品型号和控制器序号对不对得上"这个问题只能靠**同一份输出里的同一块**回答：
    BDF 定位到块 → 块里同时读出 cIndex、型号与序列号 → 三者互为证据。
    只比对 cIndex（``controller_index_of_pci``）挡不住"块被认错"这一类错误，
    因为不同厂商的输出里块边界的写法并不一致。

    ``prefix`` 是**该产品线的编址前缀**（``c`` / ``psw`` …）：返回的
    ``controller_index`` 必须与发现期的 ``controller_index_raw`` **同前缀** ——
    否则刷写前的绑定复核会拿 ``c0`` 与 ``psw0`` 相比，把一张正常的卡判成
    "控制器绑定自相矛盾"而阻断。

    任一步取不到就返回 ``None``（fail-closed），由调用方决定是否阻断。
    """
    index = controller_index_of_pci(text, pci_address)
    if index is None:
        return None
    block = controller_block_of_index(text, index) or ""
    vendor, model = infer_vendor_model(block)
    binding = {
        "controller_index": f"{prefix}{index}",
        "pci_address": normalize_or_none(pci_address or "") or "",
    }
    if model:
        binding["model"] = model
    if vendor:
        binding["vendor"] = vendor
    serial = find_serial(block)
    if serial:
        binding["serial"] = serial
    return binding


def find_serial(text: str) -> str | None:
    """取序列号（``Serial Number`` / ``Serial`` / ``SN``）；取不到返回 ``None``。

    共享实现是刻意的：序列号是"绑定证据"里比型号更硬的一条（同型号的两张卡
    序列号必然不同），各 Adapter 各写一份正则就会出现"这块有、那块没有"。
    """
    match = re.search(
        r"(?:Board\s+)?Serial\s*(?:Number|No\.?)?\s*[=:]\s*(\S+)", text or "", re.IGNORECASE
    )
    return _clean(match.group(1)) if match else None


def find_firmware_version(text: str) -> str | None:
    """取**当前运行固件**版本；排除 CLI/BIOS/NVDATA/Driver 等非运行固件字段。"""
    rows: list[tuple[str, str]] = []
    for line in (text or "").splitlines():
        match = _VERSION_ROW_RE.match(line)
        if not match:
            continue
        field, value = match.group(1).strip(), match.group(2).strip()
        if _IGNORED_VERSION_FIELDS.search(field):
            continue
        rows.append((field, value))
    for pattern in _FW_FIELD_PRIORITY:
        for field, value in rows:
            if re.search(pattern, field, re.IGNORECASE) and _VERSION_VALUE_RE.match(value):
                return value
    return None


#: 派生厂商词的最短长度。两字母词（``hp`` / ``pm``）在任意型号名里都极易误命中；
#: 手写表里点名过的短词不受这条限制。
_MIN_DERIVED_VENDOR_LEN: Final[int] = 3


def register_catalog_vendors(vendors: Iterable[str]) -> None:
    """按 ``products.yaml`` 的 ``vendor`` 列**追加**厂商词表（不取代手写表）。

    **为什么只追加、不整体生成**：手写表里有两类词产品表根本没有 ——

    * 整机厂的卡品牌（Dell / HPE / Lenovo / IBM / Inspur / Huawei / H3C …）：
      ``storcli64`` 在 OEM 机器上打的就是这些名字，而产品表里没有对应产品线；
    * 别名与系列名（``perc`` / ``poweredge`` → Dell，``lsi`` / ``megaraid`` → Broadcom，
      ``thinksystem`` → Lenovo …）：YAML 里没有承载它们的位置。

    整体重生成会把这两类一起丢掉，PERC / ThinkSystem 卡又回落成工具厂商 —— 正是
    2026-10 那次「选中的 Stars 型号与扫出的 Linkdata 不一致」的同一个坑。

    派生规则（顺序仍然敏感，理由见 :data:`_BASE_VENDOR_TOKENS`）：

    * 手写表原序在前：``hpe`` 先于 ``hp``、``starshba`` 先于 ``stars`` 不被搅乱；
    * 新词取 vendor 原名的小写、按**长度倒序**追加：``StarsHBA`` 这种"厂商名与型号
      连写"的串中间没有词边界，短词在前会把长词吃掉；
    * 与手写词条重名的跳过 —— 保留手写表里的规范写法（表里写 ``broadcom``，
      仍归到 ``Broadcom``）；
    * 短于 :data:`_MIN_DERIVED_VENDOR_LEN` 的词丢弃（两字母词误命中率太高）。

    **语义是"以最后一次成功读表为准"**：每次按传入集合重建，不累加。调用方
    （:func:`firmware_manager.catalog.load_catalog`）只在解析成功时传入实际 vendor 列；
    读表失败（文件不存在 / YAML 写坏）时保留上一次的词 —— 宁可多认一个真厂商，
    也不让已识别的卡退回工具厂商。
    """
    global _VENDOR_TOKENS, _STRIPPABLE_PREFIXES

    known_tokens = {token for token, _ in _BASE_VENDOR_TOKENS}
    known_prefixes = set(_BASE_STRIPPABLE_PREFIXES)
    extra_tokens: list[tuple[str, str]] = []
    extra_prefixes: list[str] = []
    for raw in vendors:
        name = " ".join(str(raw or "").split())
        token = name.lower()
        if len(token) < _MIN_DERIVED_VENDOR_LEN or token in known_tokens:
            continue
        known_tokens.add(token)
        extra_tokens.append((token, name))
        if token not in known_prefixes:
            known_prefixes.add(token)
            extra_prefixes.append(token)
    # 长的先试：派生词之间也可能互为前缀（将来的 ``zktl`` / ``zktlhba`` 之类）。
    extra_tokens.sort(key=lambda item: len(item[0]), reverse=True)
    extra_prefixes.sort(key=len, reverse=True)
    _VENDOR_TOKENS = _BASE_VENDOR_TOKENS + tuple(extra_tokens)
    _STRIPPABLE_PREFIXES = _BASE_STRIPPABLE_PREFIXES + tuple(extra_prefixes)


def infer_vendor_model(
    text: str,
    *,
    default_vendor: str | None = None,
) -> tuple[str | None, str | None]:
    """从设备文本如实推断 ``(vendor, model)``，推不出厂商才回落到 ``default_vendor``。

    ``default_vendor`` 是"该工具对应厂商"的兜底（如 storcli → Broadcom），
    **只在文本里没有任何厂商线索时使用** —— 否则 OEM 卡会被一律错报成工具厂商。

    词表 = 手写基座 + ``products.yaml`` 的 ``vendor`` 列（见
    :func:`register_catalog_vendors`），新增厂商不用改本文件。
    """
    product = None
    for pattern in _PRODUCT_FIELDS:
        product = _field(text, pattern)
        if product:
            break
    if not product:
        return (default_vendor, None)

    lowered = product.lower()
    vendor = None
    for token, canonical in _VENDOR_TOKENS:
        if re.search(rf"\b{re.escape(token)}", lowered):
            vendor = canonical
            break
    model = _strip_vendor_prefix(product, lowered)
    return (vendor or default_vendor, model)


def _strip_vendor_prefix(product: str, lowered: str) -> str | None:
    """剥掉型号名开头的厂商词（保留 ``MegaRAID`` 这类产品系列名）。"""
    for prefix in _STRIPPABLE_PREFIXES:
        if lowered.startswith(prefix):
            rest = product[len(prefix) :].strip(" -")
            cleaned = _clean(rest)
            if cleaned:
                return cleaned
    return _clean(product)


# ---------------------------------------------------------------------- #
# PCI 厂商/设备 ID（"vendor id / device id → 型号"这条链路的输入）
# ---------------------------------------------------------------------- #
#: ``storcli64 show all`` 的 ``Vendor Id = 0x1000`` / ``Device Id = 0xE6`` /
#: ``SubVendor Id`` / ``SubDevice Id``。
#: ``(?<!Sub)`` 是必需的：没有它，``SubVendor Id`` 会被当成 ``Vendor Id`` 命中。
_PCI_ID_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    ("subsystem_vendor_id", r"Sub(?:system)?\s*Vendor\s*Id"),
    ("subsystem_device_id", r"Sub(?:system)?\s*Device\s*Id"),
    ("pci_vendor_id", r"(?<!Sub)Vendor\s*Id"),
    ("pci_device_id", r"(?<!Sub)Device\s*Id"),
)


def find_pci_ids(text: str) -> dict[str, str]:
    """从厂商工具文本里取 PCI 身份 ``{pci_vendor_id, pci_device_id, subsystem_*}``。

    只返回**确实取到**的键（不填假值）：这几个 ID 是"用 PCI ID 反查型号"的输入，
    猜错一个就会把卡认成另一个型号，比留空危险得多。
    取值统一规范成 4 位小写十六进制（``0xE6`` / ``E6`` / ``00e6`` → ``00e6``）。
    """
    found: dict[str, str] = {}
    for key, pattern in _PCI_ID_FIELDS:
        match = re.search(
            rf"^\s*{pattern}\s*[=:]\s*(0x[0-9a-fA-F]{{1,4}}|[0-9a-fA-F]{{1,4}})\s*$",
            text or "",
            re.IGNORECASE | re.MULTILINE,
        )
        if not match:
            continue
        raw = match.group(1).strip().lower().removeprefix("0x")
        if not raw:
            continue
        found[key] = raw.zfill(4)[-4:]
    return found


# ---------------------------------------------------------------------- #
# lspci 只读发现（无厂商工具时的命名兜底）
# ---------------------------------------------------------------------- #
#: ``lspci -nnD`` 一行：``BDF 类名 [classcode]: 描述 [ven:dev] [subven:subdev] (rev xx)``。
_LSPCI_HEAD_RE: Final[re.Pattern[str]] = re.compile(
    r"^([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}[.:][0-7])\s+(.*)$"
)
_LSPCI_CLASS_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<label>.*?)\s*\[(?P<classcode>[0-9a-fA-F]{4})\]:\s*(?P<tail>.*)$"
)
_LSPCI_ID_RE: Final[re.Pattern[str]] = re.compile(r"\[([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\]")

#: ``lspci -nnDvmm`` 的一行：``Key:<TAB>Value``（值里可以再带 ``[xxxx]`` 名称）。
#: 分隔符收 ``\s+`` 而不只认 TAB：``-mm`` 官方就是制表符，但不同 pciutils 构建
#: 偶有空格版；只认 TAB 会让"一行都解析不出来"直接退化成"这台机器没有卡"。
_LSPCI_MM_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<key>[A-Za-z][A-Za-z0-9]*):\s+(?P<value>.*)$"
)

#: 行尾的**最后一个** ``[xxxx]`` —— 那才是数值 ID。不能取第一个：
#: ``Vendor:\tAdvanced Micro Devices, Inc. [AMD] [1022]`` 里厂商名自己带方括号。
_LSPCI_MM_ID_RE: Final[re.Pattern[str]] = re.compile(r"\[([0-9a-fA-F]{4})\]\s*$")

#: PCI class code → 设备类型值（``DeviceType.value``）。取不到类型的一律跳过 ——
#: 只覆盖存储与网卡两类（本工具关心的全部设备）。
_LSPCI_CLASS_TO_TYPE: Final[dict[str, str]] = {
    "0104": "raid",  # RAID bus controller
    "0100": "hba",  # SCSI storage controller
    "0101": "hba",  # IDE interface
    "0106": "hba",  # SATA / AHCI
    "0107": "hba",  # Serial Attached SCSI (SAS)
    "0180": "hba",  # 其它 mass storage
    "0200": "nic",  # Ethernet controller
    "0201": "nic",  # Token Ring
    "0207": "ib",  # InfiniBand controller
}

#: lspci class 探测**看得见**的设备类型 —— 由 :data:`_LSPCI_CLASS_TO_TYPE` 派生，
#: 因此不会与映射表漂移。``switch`` 不在其中：PCIe Switch 是桥设备（``0604``），
#: 而桥类每台机器上都有几十个根端口，映射成 switch 会把芯片组全扫成设备（所以解析器
#: 刻意丢弃 ``0604``）。类型预筛必须据此**恒保留**看不见的类型，否则有 RAID/NIC 的
#: 机器会静默漏掉 Switch（见 ``DiscoveryEngine._prescreen_types``）。
LSPCI_DETECTABLE_TYPES: Final[frozenset[str]] = frozenset(_LSPCI_CLASS_TO_TYPE.values())

#: 没有 pci.ids 数据库时 ``lspci`` 打出的占位词（``Class [0107]: Device [1000:00e6]``）。
#: 它们不是卡名，不能当型号写进设备表。
_PLACEHOLDER_LSPCI_NAMES: Final[frozenset[str]] = frozenset({"device", "class", "unknown device"})


def _lspci_device_type(class_code: str, class_label: str) -> str | None:
    """class code 优先定类型；InfiniBand 常被打成通用网络类，用类名再校一次。"""
    code = (class_code or "").lower()
    if code.startswith("02") and "infiniband" in (class_label or "").lower():
        return "ib"
    return _LSPCI_CLASS_TO_TYPE.get(code)


def _lspci_mm_split(value: str) -> tuple[str, str]:
    """``-mm`` 的 ``Key:`` 值 → ``(名称, 数值 ID)``。

    ``SVendor:\tUnknown vendor [1ff2]`` → ``("Unknown vendor", "1ff2")``；
    没有方括号时 ID 为空（如实留空，不猜）。
    """
    text = (value or "").strip()
    match = _LSPCI_MM_ID_RE.search(text)
    if not match:
        return (_clean(text) or "", "")
    name = _clean(text[: match.start()]) or ""
    if name.lower() in _PLACEHOLDER_LSPCI_NAMES:
        name = ""
    return (name, match.group(1).lower())


def parse_lspci_mm(text: str) -> list[dict[str, str]]:
    """把 ``lspci -nnDvmm``（机器可读 + 详细）解析成只读设备清单。

    **为什么换成这个命令**（2026-09-29，用户提出"为什么识别设备要强依赖厂商工具"）：
    ``lspci -nnD`` **不带 ``-v``，打不出子系统**，于是只读发现手里只有
    ``vendor:device`` —— 而 Linkdata ``1ff2:20a2`` 这一个 ID 底下挂着
    2230-10i / 16e / 16i / 18i / 8e / 8i / 2233-16i 一整族型号，谁都分不开，
    只能靠"操作员点名择优"去猜。``-mm`` 把每台设备打成一段 ``Key:<TAB>Value``，
    ``SVendor:`` / ``SDevice:`` 就是子系统两段 —— **不需要任何厂商工具**，
    靠 PCI 身份本身就能把型号定死（见 :meth:`PciCatalog.resolve` 的精度择优）。

    真机实测（srv-003 / 172.17.235.30）::

        Slot:    0000:81:00.0
        Class:   Serial Attached SCSI controller [0107]
        Vendor:  Unknown vendor [1ff2]
        Device:  Device [20a2]
        SVendor: Unknown vendor [1ff2]
        SDevice: Device [0a21]        ← 与 products.yaml 里 2230-18i 的声明一致

    返回字段与 :func:`parse_lspci_nn` **完全一致**（``bdf`` / ``device_type`` /
    ``pci_vendor_id`` / ``pci_device_id`` / ``subsystem_vendor_id`` /
    ``subsystem_device_id`` / ``description`` / ``class_code`` / ``class_label``），
    两者的差别只有"子系统两段有没有值"。
    """
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    block: dict[str, str] = {}

    def _flush() -> None:
        slot = block.get("Slot", "")
        bdf = normalize_or_none(slot.split()[0]) if slot else None
        class_code = ""
        class_label = ""
        if "Class" in block:
            class_label, class_code = _lspci_mm_split(block["Class"])
        device_type = _lspci_device_type(class_code, class_label) if class_code else None
        vendor_id = _lspci_mm_split(block.get("Vendor", ""))[1]
        device_id = _lspci_mm_split(block.get("Device", ""))[1]
        if not (bdf and device_type and vendor_id and device_id):
            return
        description = _lspci_mm_split(block.get("Device", ""))[0]
        sub_vendor_id = _lspci_mm_split(block.get("SVendor", ""))[1]
        sub_device_id = _lspci_mm_split(block.get("SDevice", ""))[1]
        key = f"{bdf}|{vendor_id}:{device_id}"
        if key in seen:
            return
        seen.add(key)
        rows.append(
            {
                "bdf": bdf,
                "device_type": device_type,
                "pci_vendor_id": vendor_id,
                "pci_device_id": device_id,
                "subsystem_vendor_id": sub_vendor_id,
                "subsystem_device_id": sub_device_id,
                "description": description,
                "class_code": class_code,
                "class_label": class_label,
            }
        )

    for raw_line in (text or "").splitlines():
        if not raw_line.strip():
            # 空行 = 一段设备结束
            if block:
                _flush()
                block = {}
            continue
        match = _LSPCI_MM_LINE_RE.match(raw_line)
        if match:
            # ``Slot:`` 再来一次 = 上一段结束。**不能**直接覆盖：老 lspci / 某些实现
            # 不一定打空行分段，靠"键重复"兜一层，否则第一台设备会被静默吃掉。
            if match.group("key") == "Slot" and "Slot" in block:
                _flush()
                block = {}
            block[match.group("key")] = match.group("value")
            continue
        # 行内换行/续行（如 ``SDevice`` 后面的裸文本）：忽略，不参与判定
    if block:
        _flush()
    return rows


def parse_lspci_nn(text: str) -> list[dict[str, str]]:
    """把 ``lspci -nnD`` 原始输出解析成只读设备清单。

    仅保留**存储与网络类**、且能从行内取到 ``vendor:device`` 的行（本工具只处理这几类
    设备；取不到 PCI ID 的行没有匹配依据，直接跳过 —— 不猜原则）。

    每行返回字典字段：``bdf`` / ``device_type``（``raid|hba|nic|ib``）/ ``pci_vendor_id`` /
    ``pci_device_id`` / ``subsystem_vendor_id`` / ``subsystem_device_id`` / ``description``
    （去掉 ID 与 rev 后的可读卡名）/ ``class_code`` / ``class_label``。
    这些足以显示设备名称，但**不含固件版本**。

    ⚠️ **目标机没有 pci.ids 数据库时**（最小化安装的服务器很常见），``lspci`` 打不出
    类名与卡名，输出形如 ``0000:41:00.0 Class [0107]: Device [1000:00e6]``。
    此时 ``description`` 必须是**空串**而不是 "Device" —— 拿 "Device" 当型号填进设备表，
    用户会看到一台叫 "Device" 的卡；空串则由 PCI ID 目录去补真型号（见
    :mod:`firmware_manager.pci_catalog`）。
    """
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        head = _LSPCI_HEAD_RE.match(line)
        if not head:
            continue
        bdf = normalize_or_none(head.group(1))
        if not bdf:
            continue
        body = _LSPCI_CLASS_RE.match(head.group(2).strip())
        if not body:
            continue
        class_code = body.group("classcode").lower()
        device_type = _lspci_device_type(class_code, body.group("label"))
        if not device_type:
            continue
        tail = body.group("tail")
        ids = _LSPCI_ID_RE.findall(tail)
        if not ids:
            continue
        vendor_id, device_id = ids[0]
        sub_vendor_id = ids[1][0] if len(ids) > 1 else ""
        sub_device_id = ids[1][1] if len(ids) > 1 else ""
        first = _LSPCI_ID_RE.search(tail)
        description = tail[: first.start()] if first else tail
        description = _clean(re.sub(r"\(rev\s+[0-9a-fA-F]{2}\)\s*$", "", description)) or ""
        if description.lower() in _PLACEHOLDER_LSPCI_NAMES:
            # 没有 pci.ids 时的占位词，不是卡名
            description = ""
        key = f"{bdf}|{vendor_id}:{device_id}"
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "bdf": bdf,
                "device_type": device_type,
                "pci_vendor_id": vendor_id.lower(),
                "pci_device_id": device_id.lower(),
                "subsystem_vendor_id": sub_vendor_id.lower(),
                "subsystem_device_id": sub_device_id.lower(),
                "description": description,
                "class_code": class_code,
                "class_label": _clean(body.group("label")) or "",
            }
        )
    return rows
