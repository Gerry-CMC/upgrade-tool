"""产品型号配置表（``config/products.yaml``）—— "已知产品型号"的唯一来源。

**为什么需要这张表**：现场要升的往往只是少数几种卡（如 Linkdata 3260-10i），
但固件仓库的目录层级（``<类型>/<厂商>/<型号>/<版本>/``）对小白并不直观 ——
他既不知道该把 .bin 放哪儿，也说不清"我这台机器上那张卡"在仓库里叫什么。

于是把"产品型号"提升为一等公民：

* 界面上用**下拉多选**选产品型号，不再让人手敲厂商 / 型号 / 设备类型；
* 「导入固件镜像」按表里写好的 ``firmware_dir`` 落盘 —— 上传的固件自动进
  "配置表里的路径"，随后由分发流程下发到被控机；
* 「固件版本」下拉直接列出该产品目录下**已入库**的版本（上传后立即出现）；
* 扫描 / 生成计划 / 执行**只处理选中的产品**，避免误刷其它卡。

表里没有的产品型号怎么办：**手工编辑这个 YAML 文件**加一行（字段含义见上）。
如果固件已经在仓库里、只是表里没有，可以在界面上「查看产品型号与固件」→
「检查固件仓库」对比出差异 —— 它会把该补的那行内容（含 ``firmware_dir``）
原样打出来，但**只报告、不写盘**。
**GUI 刻意不提供编辑本表的入口**（V1.8）：
这张表是"支持哪些型号"的唯一权威，改错会让固件落到错误目录，
而症状要到刷写现场才出现。

**本表的行不会被自动增删**：删掉某型号的最后一个固件版本不会带走它那一行
（该型号仍被支持，只是暂时没有可刷的固件）；要下线就手工删行。

文件格式（``version`` 为 Schema 版本，缺失按 1 处理）::

    version: 1
    products:
      - model: 3260-10i
        vendor: Linkdata
        device_type: raid
        firmware_dir: raid/Linkdata/3260-10i   # 相对固件仓库根
        tool: ps3cli
        adapter: LinkdataRAIDAdapter
        upgrade_command: "ps3cli /c{c_index} download file={remote_fw} ResetNow"
        pci_ids: ["1ff2:30a2"]                 # 可带子系统：1ff2:30a2:1ff2:4010
        aliases: []
        notes: ""

``pci_ids``（可选）是"用 PCI ID 反查型号"的配置表一侧，每项形如 ``vvvv:dddd``，
**可带子系统**写成 ``vvvv:dddd:svvvv[:sdddd]``。同一 ``vendor:device`` 下若有多个
型号（同一颗芯片做成 8i / 16i 等多种板卡），**必须写子系统**才能分开 ——
不带子系统的声明是"兜底声明"，会在子系统冲突时仍然命中，把卡判给表内更靠前的那行。

``upgrade_command``（可选）是该型号的**刷写命令模板**：写了它，执行期就用它拼 flash 命令
（只允许 ``{c_index}`` / ``{remote_fw}`` / ``{device_bdf}`` 三个占位符，且可执行名必须等于本行
``tool``）；没写就用 Adapter 代码里的内置模板。厂商简写 ``/cx`` / ``xx.bin`` 会在加载时自动归一成
占位符（见 :func:`normalize_upgrade_command`）。它是主控侧配置，**不是**固件包自带的
manifest —— manifest 携带命令仍是被禁止的（§9 决策 D1）：那条链路上的文件随固件分发，
而本表只由运维人工维护、且命令的可执行名要与 ``tool`` 字段对得上。

**与固件仓库的分工**：本表只描述"产品型号 → 目录"这一层映射，不复制 manifest 的
内容。真正的版本、PCI ID、回滚能力仍然只以仓库里的 ``manifest.yaml`` 为准 ——
两处都存同一事实必然漂移，而漂移的那一侧会静默生效。
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cmp_to_key, lru_cache
from pathlib import Path
from typing import Any, Final

import yaml

from .config_codec import encode_payload, is_own_config, read_config_text, write_target
from .constants import MANIFEST_FILE_NAME, DeviceType

__all__ = [
    "CATALOG_VERSION",
    "DEFAULT_CATALOG_RELATIVE",
    "SUPPORTED_COMMAND_PLACEHOLDERS",
    "ProductCatalog",
    "ProductModel",
    "canonical_device_type",
    "catalog_path_for",
    "command_placeholders",
    "command_program",
    "device_type_display",
    "default_catalog_path",
    "load_catalog",
    "normalize_upgrade_command",
    "product_from_manifest",
    "save_catalog",
    "seed_from_repository",
    "SyncResult",
    "sync_after_deletion",
    "backfill_pci_ids",
    "versions_of",
]

#: 配置表 Schema 版本（与 ``plan_version`` 同理：跨版本不做"尽力解析"）。
CATALOG_VERSION: Final[int] = 1

#: 默认相对路径（相对**仓库根**；与 ``config/settings.yaml`` 同目录，风格一致）。
DEFAULT_CATALOG_RELATIVE: Final[str] = "config/products.yaml"

#: 设备类型的合法取值（与 :class:`DeviceType` 对齐，避免界面里出现拼写漂移）。
_DEVICE_TYPES: Final[frozenset[str]] = frozenset(item.value for item in DeviceType)

#: 友好别名 → 规范值（键是已 strip/lower 的形态）。
#: 产品表里允许写 ``PCIe Switch`` / ``IB card``（比裸 ``switch`` / ``ib`` 更贴合
#: 厂家叫法，且能把 IB 与未来的 IB switch 区分开），加载时归一成
#: ``switch`` / ``ib`` —— 别名只活在 YAML 一侧，下游（:class:`DeviceType` 枚举、
#: ``(tool, device_type)`` Adapter 解析、发现顺序、DB 记录）仍只认规范值。
#: 不引入"多一个枚举值"是因为 ``PCIe Switch`` / ``IB card`` 带空格与大小写，而全链路都对
#: device_type 做 strip/lower，扩枚举反而会把归一负担扩散到每一处比较点。
_DEVICE_TYPE_ALIASES: Final[dict[str, str]] = {
    "pcie switch": "switch",
    "pcie-switch": "switch",
    "pcie_switch": "switch",
    "pcieswitch": "switch",
    "ib card": "ib",
    "ib-card": "ib",
    "ib_card": "ib",
    "ibcard": "ib",
}

#: 设备类型 → 界面展示名（``switch`` → ``PCIe Switch``、``ib`` → ``IB card``，其余走大写）。
#: 只改展示、不改存储值：DB / 命令匹配 / PCI 目录都按规范值比对。
_DEVICE_TYPE_DISPLAY: Final[dict[str, str]] = {"switch": "PCIe Switch", "ib": "IB card"}


def canonical_device_type(raw: object) -> str:
    """把产品表里的设备类型归一成规范值（``PCIe Switch`` → ``switch``）。

    不认识的值返回其 strip/lower 形态（交由 :meth:`ProductModel.__post_init__`
    对照 :data:`_DEVICE_TYPES` 判合法），不在这一步猜。
    """
    kind = str(raw or "").strip().lower()
    return _DEVICE_TYPE_ALIASES.get(kind, kind)


def device_type_display(kind: object) -> str:
    """设备类型 → 展示名（``switch`` → ``PCIe Switch``，其余大写；未知原样返回）。"""
    text = str(kind or "").strip().lower()
    return _DEVICE_TYPE_DISPLAY.get(text, text.upper())


#: 归一化时丢弃的字符：空格、连字符、下划线、点、括号。
_NORMALIZE_DROP: Final[re.Pattern[str]] = re.compile(r"[\s\-_.()（）\[\]]+")

#: 一条 PCI ID 的标准形态：``vvvv:dddd``，**可再带子系统**：
#: ``vvvv:dddd:svvvv``（只给子系统厂商）或 ``vvvv:dddd:svvvv:sdddd``（给全）。
#: 每段 4 位十六进制、小写。
#:
#: 为什么允许带子系统：同一颗芯片会做成 8i / 16i 多种板卡，``vendor:device``
#: **完全相同**（如 9560-16i 与 9560-8i 都是 ``1000:10e2``），只按前两段判会把
#: 两张卡认成同一型号。子系统 ID 是 PCI 规范里"板卡级"的区分手段，固件包的
#: ``identity.pci`` 早已声明过，这里只是让配置表能表达同一件事。
_PCI_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{4}(?::[0-9a-f]{4}){0,2}$")

#: 单个 PCI 段（4 位十六进制、小写）。用于拼装与校验四元组。
_HEX4_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{4}$")

# ---------------------------------------------------------------------- #
# 升级命令模板（``upgrade_command``）的归一与安全边界
# ---------------------------------------------------------------------- #
#: 模板里允许的占位符。**与 Adapter 的 ``.format()`` 调用点同名**：多一个名字就要多一个
#: Adapter 侧的传参口径，少一个名字则模板永远填不满 —— 两边必须钉在同一份清单上。
#: ``{device_bdf}`` 供**按设备 BDF 寻址**的 CLI（如 sxe2cli 的 ``-d 0000:27:00.0``）代入
#: 归一后的完整 ``dddd:bb:dd.f``；其余仍只有 ``{c_index}``（工具侧序号）与 ``{remote_fw}``。
SUPPORTED_COMMAND_PLACEHOLDERS: Final[frozenset[str]] = frozenset(
    {"c_index", "remote_fw", "device_bdf"}
)

#: 厂商文档里的固件文件名写法（``xx.bin`` / ``XX.BIN``）→ ``{remote_fw}``。
_COMMAND_FILE_TOKEN: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w./-])x{2,}\.bin(?![\w.-])", re.IGNORECASE
)

#: 厂商文档里的序号写法 ``/cx`` / ``/px`` / ``/pswx`` → ``/前缀{c_index}``。
#: 各家 CLI 把"控制器 c / 端口 p / 交换机 psw"都用同一个十进制序号填在这里，
#: 所以归一到同一个 ``{c_index}``（语义是"工具侧的设备序号"，不限于 RAID 控制器）。
#: 只认 ``/`` 开头的形参，因此 ``shca_x`` 这类**设备名**不会被误改（见下方文档）。
_COMMAND_INDEX_TOKEN: Final[re.Pattern[str]] = re.compile(r"(?<![\w./-])/([a-zA-Z]+)[xX](?![\w.-])")

#: 命令里不允许出现的 shell 元字符（与 manifest 的 §28 恶意输入口径同源）。
_COMMAND_METACHARS: Final[re.Pattern[str]] = re.compile(r"[;&|`$><\n\r]|\$\(|&&|\|\|")

#: 模板里出现的全部 ``{...}`` 占位符名。
_COMMAND_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(r"\{([^{}]*)\}")

#: 可执行名：裸程序名（不允许绝对路径、目录前缀或 shell 词法）。
_COMMAND_PROGRAM: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._-]+$")

#: 产品表里尚未支持"自动代入"的命令形态（供人读，不影响入库）：
#: ``shcacli upgrade -d shca_x …`` 里的 ``shca_x`` 是**设备名**不是序号，没有 Adapter
#: 能替它算出该填 ``shca0`` 还是 ``shca1`` —— 保留原样，IB 实现 Adapter 时再定口径。
_WHITESPACE: Final[re.Pattern[str]] = re.compile(r"\s+")


def normalize_upgrade_command(raw: str, *, field: str = "upgrade_command") -> str:
    """把厂商文档里的命令写法归一成可执行的**模板**，并做安全校验。

    归一规则（只做这三件确定性的事，其余原样保留）：

    1. 空白折叠成单个空格（厂商表里常出现 ``-i  xx.bin`` 这种双空格）；
    2. ``xx.bin`` → ``{remote_fw}``（执行期代入**已上传并复校过哈希**的远端路径）；
    3. ``/cx`` 这类"``/``前缀 + x"→ ``/前缀{c_index}``（执行期代入反查到的设备序号）。

    已经写成 ``{c_index}`` / ``{remote_fw}`` 的输入原样通过（幂等：``save_catalog``
    重写本文件时不得把归一后的模板再改一遍）。

    ``field`` 只用于**错误文案**（``upgrade_command`` / ``cpld_upgrade_command``）：
    两个组件的命令规则完全相同，但报错必须点名是哪一个键，否则用户不知道该改哪一行。

    拒绝（抛 :class:`ValueError`，由 ``load_catalog`` 记进 ``problems`` 并跳过该行）：
    shell 元字符、未知占位符、没有 ``{remote_fw}``、可执行名带路径或目录。
    这不是洁癖：本表的命令**会被拼进目标机上执行的字符串**，而产品表的编辑门槛远低于
    代码评审 —— 放开一个 ``;`` 就等于把"改 YAML 即可在目标机执行任意命令"这条路
    重新打开（§9 决策 D1 当初禁止 manifest 携带命令，理由全在这里）。
    """
    text = _WHITESPACE.sub(" ", str(raw or "").strip())
    if not text:
        msg = f"{field} 不能是空串（不刷写就别写这个字段）"
        raise ValueError(msg)
    if _COMMAND_METACHARS.search(text):
        msg = f"{field} 含 shell 元字符，拒绝入库：{raw!r}（§28 恶意输入 fail-fast）"
        raise ValueError(msg)
    text = _COMMAND_FILE_TOKEN.sub("{remote_fw}", text)
    text = _COMMAND_INDEX_TOKEN.sub(lambda m: f"/{m.group(1)}{{c_index}}", text)

    unknown = sorted(
        name
        for name in _COMMAND_PLACEHOLDER.findall(text)
        if name not in SUPPORTED_COMMAND_PLACEHOLDERS
    )
    if unknown:
        allowed = " / ".join(sorted(SUPPORTED_COMMAND_PLACEHOLDERS))
        msg = f"{field} 含未知占位符 {unknown}；本工具只认 {allowed}：{raw!r}"
        raise ValueError(msg)
    if "{remote_fw}" not in text:
        msg = f"{field} 必须包含 {{remote_fw}}（否则不知道该刷哪个文件）：{text!r}"
        raise ValueError(msg)
    if command_program(text) is None:
        msg = f"{field} 必须以裸可执行名开头（不能带路径）：{text!r}"
        raise ValueError(msg)
    return text


def command_program(template: str) -> str | None:
    """取模板的可执行名（首个 token）；不是裸程序名则返回 ``None``。"""
    tokens = str(template or "").split()
    if not tokens:
        return None
    program = tokens[0]
    return program if _COMMAND_PROGRAM.match(program) else None


def _normalize_command_field(product: ProductModel, name: str, *, tool: str) -> None:
    """把 ``product`` 上名为 ``name`` 的命令模板字段就地归一 + 自证。

    ``upgrade_command``（固件主体）与 ``cpld_upgrade_command``（CPLD 逻辑）走**同一份**
    规则：:func:`normalize_upgrade_command` 归一，再要求「可执行名 == 本行 ``tool``」。
    两份实现会让两条命令的安全边界漂移，而其中一条是往 CPLD 区刷写的 —— 刷错不可逆。
    """
    command = str(getattr(product, name) or "").strip()
    if not command:
        # 空串（含只写空白）一律落成空串：``to_payload`` 据非空判断写不写该键，
        # 留着纯空白会让「没填」在下次读回时变成一个无效字段。
        object.__setattr__(product, name, "")
        return
    normalized = normalize_upgrade_command(command, field=name)
    object.__setattr__(product, name, normalized)
    program = command_program(normalized)
    if tool and program != tool:
        msg = (
            f"{product.model}：{name} 的可执行名 {program!r} "
            f"与 tool {tool!r} 不一致"
            "（命令要么用错工具，要么 tool 字段填错，两者必有一处是笔误）"
        )
        raise ValueError(msg)


def command_placeholders(template: str) -> frozenset[str]:
    """模板里出现的占位符名集合（调用方据此判断"能不能填得满"）。"""
    return frozenset(name for name in _COMMAND_PLACEHOLDER.findall(str(template or "")))


@lru_cache(maxsize=4096)  # 设备表重画时同一批串要归一 15 万次，纯函数可缓存（2026-10-29）
def _norm(text: str | None) -> str:
    """归一化比较键：小写 + 去分隔符（``RS3DC080`` / ``rs3-dc080`` 视为同一型号）。"""
    return _NORMALIZE_DROP.sub("", str(text or "").strip().lower())


def _norm_hex4(raw: str | None) -> str | None:
    """单个 PCI 段归一成 4 位小写十六进制（``0x1000`` / ``1000`` → ``1000``）。

    不合法返回 ``None``。**不做 zfill 补齐**：配置表里写 ``10e`` 这种半截值应当
    报错而不是被猜成 ``010e`` —— 猜错一个 ID 就会把卡认成另一个型号。
    """
    text = str(raw or "").strip().lower().replace("0x", "")
    return text if _HEX4_RE.match(text) else None


def _norm_pci(raw: str | None) -> str | None:
    """把宽输入归一成 ``vvvv:dddd[:svvvv[:sdddd]]``。

    合法返回小写标准形；不合法返回 ``None``（不猜、不半截入库）。lspci、manifest、
    人工手填三种来源的写法差异全靠这一处收口（``0x1000 0x00bb`` / ``1000-00bb`` /
    ``1000:00bb`` 都成 ``1000:00bb``；子系统可只写一半，也可以完全省略）。
    """
    text = str(raw or "").strip().lower().replace("0x", "")
    parts = [part for part in re.split(r"[\s:._-]+", text) if part]
    if not 2 <= len(parts) <= 4:
        return None
    candidate = ":".join(parts)
    return candidate if _PCI_ID_RE.match(candidate) else None


def _pci_parts(
    raw: str | None,
) -> tuple[str, str, str | None, str | None] | None:
    """拆一条 PCI ID → ``(vendor, device, subvendor, subdevice)``；不合法返回 ``None``。

    子系统缺位一律归一成 ``None``（而不是空串），这样"未声明子系统"与"声明了空子系统"
    不会变成两种语义 —— 下游只需判 ``is None``。
    """
    norm = _norm_pci(raw)
    if norm is None:
        return None
    parts = norm.split(":")
    subvendor = parts[2] if len(parts) > 2 else None
    subdevice = parts[3] if len(parts) > 3 else None
    return parts[0], parts[1], subvendor, subdevice


def _pci_join(
    vendor: str | None,
    device: str | None,
    subvendor: str | None = None,
    subdevice: str | None = None,
) -> str | None:
    """四元组 → 标准形 ``vvvv:dddd[:svvvv[:sdddd]]``；任一段非法即整体返回 ``None``。

    只给了 ``subdevice`` 而没给 ``subvendor`` 时按"未声明子系统"处理：子系统是
    "厂商 + 设备"一对，缺一半无法与设备侧比对（与 Manifest 的 ``identity.pci`` 同口径）。
    """
    norm_vendor = _norm_hex4(vendor)
    norm_device = _norm_hex4(device)
    if not norm_vendor or not norm_device:
        return None
    norm_subvendor = _norm_hex4(subvendor) if subvendor else None
    norm_subdevice = _norm_hex4(subdevice) if subdevice else None
    if not norm_subvendor:
        return f"{norm_vendor}:{norm_device}"
    if not norm_subdevice:
        return f"{norm_vendor}:{norm_device}:{norm_subvendor}"
    return f"{norm_vendor}:{norm_device}:{norm_subvendor}:{norm_subdevice}"


def _pci_specificity(raw: str | None) -> int:
    """一条 PCI ID 声明的精度：带子系统 4 / 只带子系统厂商 3 / 仅 vendor+device 2。

    与 :class:`~firmware_manager.pci_catalog.PciEntry.specificity` 同一口径 ——
    两处都用来回答"哪条声明更具体"。
    """
    parts = _pci_parts(raw)
    if parts is None:
        return 0
    _, _, subvendor, subdevice = parts
    if subvendor and subdevice:
        return 4
    return 3 if subvendor else 2


def _safe_relative(raw: str) -> str:
    """校验 ``firmware_dir``：必须是**仓库内**的相对路径（禁绝对路径与 ``..`` 上跳）。

    与固件仓库的 ``firmware.file`` 同一口径：允许写进表里的路径必须是仓库内部位置，
    否则"上传即落盘"会变成"上传即写任意目录"。

    注意 ``/etc/x`` 与 ``C:/x`` 都要在**剥掉前后斜杠之前**判定：Windows 上
    ``Path("/etc/x").is_absolute()`` 是 ``False``（没有盘符），只靠 ``Path`` 判会漏。
    """
    text = str(raw or "").strip().replace("\\", "/")
    if text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        msg = f"firmware_dir 必须是相对固件仓库根的路径：{raw!r}"
        raise ValueError(msg)
    parts = [part for part in text.split("/") if part]
    if not parts:
        msg = "firmware_dir 不能为空"
        raise ValueError(msg)
    if any(part in {".", ".."} for part in parts):
        msg = f"firmware_dir 不允许包含 . 或 .. 上跳：{raw!r}"
        raise ValueError(msg)
    return "/".join(parts)


#: 厂商名被**隐藏**（``display_vendor`` 写了但留空）时，firmware_dir 路径里厂商段的占位显示。
#: 用 ``—`` 与界面其它"取不到值"占位口径一致；它不是真实厂商名，客户看不出被遮的是谁。
_VENDOR_HIDDEN_SEGMENT: Final[str] = "—"


def _read_display_vendor(raw: dict) -> str | None:
    """从 YAML 原始行读 ``display_vendor`` 的**三态**（缺字段 ≠ 空值）。

    * 本行**没有**这个键 → 返回 ``None``（客户侧显示真实厂商名，既有行为不变）；
    * 写了 ``display_vendor:``（值为 null 或空）→ 返回 ``""``（客户侧**不显示**厂商名）；
    * 写了中性名 → 去首尾空白后返回。

    必须在这里区分"缺字段"与"空值"：若在构造前就把缺字段折算成 ``""``，"隐藏"和"不洗"就再也分不开。
    """
    if "display_vendor" not in raw:
        return None
    value = raw["display_vendor"]
    return str(value).strip() if value is not None else ""


#: ``enabled`` 认的写法（大小写不敏感）：布尔本体 + YAML/人手里常写成的那几种串。
_ENABLED_TRUE_WORDS: Final[frozenset[str]] = frozenset({"true", "yes", "y", "1", "on"})
_ENABLED_FALSE_WORDS: Final[frozenset[str]] = frozenset({"false", "no", "n", "0", "off"})


def _read_enabled(raw: dict) -> tuple[bool, str | None]:
    """读 ``enabled``，返回 ``(是否启用, 问题描述或 None)``。

    **缺失即启用**（返回 ``True``）：绝大多数行根本不写这个字段，它们是正常在册的。

    值认两类：YAML 原生布尔（``enabled: false``）与写成字符串的常见说法
    （``"no"`` / ``"0"`` / ``"off"`` 等）。**认不出来的取值一律按启用处理**并回一句
    问题描述 —— 这一条是 fail-open：把 ``enabled: fasle``（笔误）猜成"停用"，会让
    一批真实的卡从设备页与升级范围里静默消失，那比多显示一行严重得多。
    """
    if "enabled" not in raw:
        return True, None
    value = raw["enabled"]
    if isinstance(value, bool):
        return value, None
    text = str(value).strip().lower() if value is not None else ""
    if text in _ENABLED_TRUE_WORDS:
        return True, None
    if text in _ENABLED_FALSE_WORDS:
        return False, None
    return True, (
        f"enabled 的值 {value!r} 认不出来（只认 true / false）—— 本行按**启用**处理；"
        "要停用请写 enabled: false"
    )


@dataclass(frozen=True, slots=True)
class ProductModel:
    """一行产品型号配置。"""

    model: str
    vendor: str
    device_type: str
    #: 相对**固件仓库根**的目录，如 ``raid/Linkdata/3260-10i``。
    #: 「导入固件镜像」会把 .bin 落到 ``<仓库根>/<firmware_dir>/<版本>/``。
    firmware_dir: str
    #: **客户可见的厂商展示名**（可选，**三态**）。只影响**界面显示**：产品下拉 label、
    #: 「查看产品型号与固件」厂商列、扫描设备表「厂商 / 型号」列、以及 firmware_dir 路径里
    #: 那一段厂商名都据它洗；内部 ``vendor``（身份键 :attr:`key`、扫描厂商收窄、落盘、DB）
    #: 仍是真实厂商名，逻辑零改动。三态：
    #: * ``None``（YAML 里**没写**该字段）→ 显示真实 ``vendor``（既有行为）；
    #: * ``""``（写了但**留空**，如 ``display_vendor:``）→ 客户侧**不显示厂商名**（只剩型号）；
    #: * 非空串 → 显示该中性名。
    #: 用于"个别厂商名不便对客户展示"—— 真名留在表里给运维核对，客户侧被洗成中性名或隐藏。
    display_vendor: str | None = None
    tool: str = ""
    #: **已废弃**：实现由 ``(tool, device_type)`` 经
    #: :func:`firmware_manager.adapters.families.resolve_adapter_name` 自动解析，
    #: 不再需要逐行点名类名。保留字段只为兼容旧表；
    #: 填了且与解析结果矛盾时会在加载时报 problem（不静默忽略）。
    adapter: str = ""
    aliases: tuple[str, ...] = ()
    #: 该型号的 PCI ID 列表，形如 ``("1000:00bb",)`` 或带子系统的
    #: ``("1000:10e2:1000:4010",)``。lspci 只读发现、或现场型号名读不回来时，
    #: 靠它把设备对应到本型号 —— 比型号字符串可靠得多。
    #:
    #: **同一 ``vendor:device`` 有多个型号时必须写子系统**（否则只能靠表内顺序，
    #: 见 :meth:`ProductCatalog.find_device_product`）。
    pci_ids: tuple[str, ...] = ()
    #: 刷写命令模板（如 ``ps3cli /c{c_index} download file={remote_fw} ResetNow``）。
    #: 入库时已归一（厂商简写 ``/cx`` / ``xx.bin`` 转成占位符），见
    #: :func:`normalize_upgrade_command`。非空时，**且工具名与本行 ``tool`` 一致**，
    #: 执行期会覆盖 Adapter 内置的 flash 模板；空串表示"按 Adapter 内置命令刷"。
    upgrade_command: str = ""
    #: **CPLD 组件**的刷写命令模板（组件化升级，2026-10-15）；空串 = 用 Adapter 内置模板。
    #:
    #: 与 upgrade_command 完全同构：同样人工编辑、同样过 _flash_override 的三道自证、
    #: 同样「可执行名必须是本行 tool」。之所以要单独一个键而不是复用 upgrade_command：
    #: 两个组件刷的是**不同镜像、不同子命令**，共用一键必然把其中一个刷错。
    cpld_upgrade_command: str = ""
    notes: str = ""
    #: **是否启用**（默认 ``True``）。``enabled: false`` 是『长期停用、但实现与目录都留着』
    #: 的一等表达：这一行**仍在表里**（身份、固件目录、工具声明都不丢，:func:`save_catalog`
    #: 往返原样写回），但不参与产品下拉、设备→产品反查、PCI 身份目录、CLI 点名 ——
    #: 停用等于『这张卡本次不归我管』，界面上它就归入『未在册』那一堆（见
    #: :func:`firmware_manager.product_scope.split_unregistered_rows`）。
    #:
    #: **为什么不用 ``#`` 注释整行来表达停用**：注释是**文本层**的，而本表会被工具整体
    #: 重写（PCI 回填 :func:`backfill_pci_ids`、上传固件关联工具都会调 :func:`save_catalog`），
    #: 任何一次重写都把 ``#`` 注释行**永久抹掉** —— 『停用』于是在用户不知情时失效，
    #: 那张卡又回来了。字段是**数据层**的：读得回、写得出，界面也能如实说出这行是停用的。
    enabled: bool = True

    def __post_init__(self) -> None:
        if not self.model.strip():
            msg = "产品型号（model）不能为空"
            raise ValueError(msg)
        if not self.vendor.strip():
            msg = f"{self.model}：厂商（vendor）不能为空"
            raise ValueError(msg)
        if not isinstance(self.enabled, bool):
            # 走 :meth:`with_changes` 时最容易误传（``enabled="no"`` 是非空串 → 真值，
            # 静默变成"启用"）。宁当场拒绝这一行，也不留一个"写着停用却还在刷"的型号。
            msg = f"{self.model}：enabled 只能是布尔值，实得 {self.enabled!r}"
            raise ValueError(msg)
        # 展示名三态：只在"本行写了这个字段"时 strip；缺失保持 ``None``，绝不折算成空串
        # （空串是"故意隐藏"，与"没写=显示真名"语义相反，见 :attr:`vendor_display`）。
        if self.display_vendor is not None:
            object.__setattr__(self, "display_vendor", self.display_vendor.strip())
        kind = canonical_device_type(self.device_type)
        if kind not in _DEVICE_TYPES:
            allowed = " / ".join(sorted(_DEVICE_TYPES))
            msg = f"{self.model}：设备类型 {self.device_type!r} 不合法，可选 {allowed}"
            raise ValueError(msg)
        # 别名（如 ``PCIe Switch``）在入库时收敛成规范值：下游一律按 ``switch`` 比对。
        object.__setattr__(self, "device_type", kind)
        _safe_relative(self.firmware_dir)
        # PCI ID 逐条归一并去重；任一条不合法即 fail-fast（宁可报清楚，不许静默漏匹配）。
        normalized: list[str] = []
        for item in self.pci_ids:
            norm = _norm_pci(item)
            if norm is None:
                msg = (
                    f"{self.model}：PCI ID {item!r} 不合法"
                    "（应为 vvvv:dddd，可带子系统写成 vvvv:dddd:svvvv[:sdddd]，均为 4 位十六进制）"
                )
                raise ValueError(msg)
            if norm not in normalized:
                normalized.append(norm)
        object.__setattr__(self, "pci_ids", tuple(normalized))
        # 命令模板：入库即归一 + 安全校验（不合法就整行拒，不允许半截模板流到执行期）。
        # 两个组件各一条命令，规则完全同源（见 _normalize_command_field）：
        #   firmware → upgrade_command；cpld → cpld_upgrade_command（2026-10-16 接通）。
        _normalize_command_field(self, "upgrade_command", tool=self.tool)
        _normalize_command_field(self, "cpld_upgrade_command", tool=self.tool)

    # ------------------------------------------------------------------ #
    # 展示 / 身份
    # ------------------------------------------------------------------ #
    @property
    def resolved_adapter(self) -> str:
        """本行应当使用的 Adapter 类名（``(tool, device_type)`` 解析结果）。

        这是**执行期真正生效**的那个名字。``adapter:`` 字段降级为可选：
        写着且与解析结果一致时无副作用，矛盾时由 :func:`load_catalog` 记 problem。
        """
        from .adapters.families import resolve_adapter_name

        return resolve_adapter_name(self.tool, self.device_type) or ""

    @property
    def key(self) -> str:
        """稳定身份键（厂商 + 型号，均归一化）—— 界面选择集、计划过滤都用它。"""
        return f"{_norm(self.vendor)}::{_norm(self.model)}"

    @property
    def vendor_display(self) -> str:
        """客户可见厂商名（三态，见 :attr:`display_vendor`）。

        字段缺失（``None``）→ 真实 ``vendor``；写了且留空（``""``）→ **空串＝不显示厂商名**；
        写了中性名 → 用中性名。``""`` 与 ``None`` **不等价**：前者是"故意对客户隐藏"。
        """
        if self.display_vendor is None:
            return self.vendor
        return self.display_vendor

    @property
    def firmware_dir_display(self) -> str:
        """**展示用**固件目录：设了 ``display_vendor`` 时，把路径里等于真实厂商名的那段换成中性名。

        仅用于界面显示 —— 真实的 :attr:`firmware_dir` 仍是落盘 / 上传 / 匹配用的原始路径，
        绝不在此改写。目录约定为 ``<类型>/<厂商>/<型号>``，按**整段**大小写不敏感替换厂商段；
        换不到（路径里没有该厂商段）就原样返回，不猜。
        """
        if self.display_vendor is None:
            return self.firmware_dir
        # 写了字段就要洗掉路径里的厂商段：有中性名用中性名，留空（隐藏）用占位符 ``—``。
        replacement = self.display_vendor or _VENDOR_HIDDEN_SEGMENT
        real = self.vendor.strip().lower()
        parts = self.firmware_dir.split("/")
        swapped = [replacement if seg.strip().lower() == real else seg for seg in parts]
        return "/".join(swapped)

    @property
    def label(self) -> str:
        """下拉里显示的一行文本（类型走 ``device_type_display``、厂商走 :attr:`vendor_display`）。

        厂商被隐藏（:attr:`vendor_display` 为空串）时不留前导空格，只显示「型号（类型）」。
        """
        maker = self.vendor_display
        prefix = f"{maker} " if maker else ""
        return f"{prefix}{self.model}（{device_type_display(self.device_type)}）"

    @property
    def type_enum(self) -> DeviceType:
        return DeviceType(self.device_type.strip().lower())

    def pci_match_level(
        self,
        *,
        pci_vendor_id: str | None,
        pci_device_id: str | None,
        subsystem_vendor_id: str | None = None,
        subsystem_device_id: str | None = None,
    ) -> int:
        """设备命中本型号 ``pci_ids`` 的**最高精度**；未命中返回 ``0``。

        精度分级（与 :func:`_pci_specificity` 同一套刻度）：

        =====  ============================================================
        4      子系统厂商 + 子系统设备都对上
        3      只对上子系统厂商（或只声明到子系统厂商）
        2      仅 ``vendor:device`` 对上（声明未带子系统，或设备没报子系统）
        =====  ============================================================

        **判 0 的两种情形**：

        * ``vendor:device`` 就对不上；
        * 设备**报了**子系统，而本行对同一个 ``vendor:device`` 声明过子系统、
          报的值却都不在其中 —— 这是**确定冲突**，这张卡不是本型号。

        第二条是"同 ``vendor:device`` 的两个型号能分开"的关键：9560-16i 声明
        ``1000:10e2:1000:4010``，现场报 ``4020`` 时它必须**让位**给 8i，而不是
        因为 ``vendor:device`` 相同就抢先命中。

        设备**没报**子系统时不做冲突判定（信息不足即退化）：此时带子系统的声明与
        不带子系统的声明同为 2 分，仍由表内顺序决定 —— 这是 PCI 粒度本身的极限，
        不是配置能解决的。
        """
        if not self.pci_ids or not pci_vendor_id or not pci_device_id:
            return 0
        want_vendor = _norm_hex4(pci_vendor_id)
        want_device = _norm_hex4(pci_device_id)
        if not want_vendor or not want_device:
            return 0
        have_subvendor = _norm_hex4(subsystem_vendor_id) if subsystem_vendor_id else None
        have_subdevice = _norm_hex4(subsystem_device_id) if subsystem_device_id else None

        best = 0
        for item in self.pci_ids:
            parts = _pci_parts(item)
            if parts is None:  # pragma: no cover - __post_init__ 已保证合法
                continue
            vendor, device, subvendor, subdevice = parts
            if vendor != want_vendor or device != want_device:
                continue
            level = 2
            if subvendor is not None and have_subvendor is not None:
                if subvendor != have_subvendor:
                    continue  # 确定冲突：本行声明过子系统，设备报的不是它
                level += 1
            if subdevice is not None and have_subdevice is not None:
                if subdevice != have_subdevice:
                    continue
                level += 1
            best = max(best, level)
        return best

    def matches_pci(
        self,
        *,
        pci_vendor_id: str | None,
        pci_device_id: str | None,
        subsystem_vendor_id: str | None = None,
        subsystem_device_id: str | None = None,
    ) -> bool:
        """设备的 PCI ID 是否命中本型号登记的任一 ``pci_ids``（即 :meth:`pci_match_level` > 0）。

        这是**最强判据**：PCI ID 由硬件直接上报，不受型号名字符串（OEM 前缀、
        大小写、连字符）影响。lspci 只读发现出来的设备尤其依赖它来定名。

        子系统参数可选：给了就能把"同 ``vendor:device`` 不同板卡"的两行分开；
        不给则退化为只看前两段（与旧行为完全一致）。
        """
        return (
            self.pci_match_level(
                pci_vendor_id=pci_vendor_id,
                pci_device_id=pci_device_id,
                subsystem_vendor_id=subsystem_vendor_id,
                subsystem_device_id=subsystem_device_id,
            )
            > 0
        )

    def matches(
        self,
        *,
        vendor: str | None,
        model: str | None,
        strict_vendor: bool = False,
        pci_vendor_id: str | None = None,
        pci_device_id: str | None = None,
        subsystem_vendor_id: str | None = None,
        subsystem_device_id: str | None = None,
    ) -> bool:
        """设备现场报告的厂商/型号是否属于本产品。

        **判定以型号为准**，判定方式用归一化包含而非严格相等：目标机读回的型号常带
        前后缀（``LSI MegaRAID 9560-16i``、``Intel(R) RS3DC080``），严格相等会让
        "明明选了这张卡却扫不到" —— 而"扫不到"是现场最难自证的一类问题。

        ``strict_vendor=True`` 时**额外**要求厂商也匹配。它由
        :meth:`ProductCatalog.find_device_product` 用作第一轮收窄：
        先按"型号 + 厂商"找，找不到再放宽到只看型号。这样同型号跨厂商的罕见撞名
        优先被厂商分开，而厂商读不到 / 报成别家（LSI vs broadcom）时也不会漏。

        子系统参数直接透传给 :meth:`matches_pci`：同 ``vendor:device`` 的两行，
        靠它把"报 4010 的那台"判给 16i、"报 4020 的那台"判给 8i。
        """
        # PCI ID 命中优先且最可靠：型号名可能读不到 / 报成别家，PCI ID 不会。
        if self.matches_pci(
            pci_vendor_id=pci_vendor_id,
            pci_device_id=pci_device_id,
            subsystem_vendor_id=subsystem_vendor_id,
            subsystem_device_id=subsystem_device_id,
        ):
            return True
        device_model = _norm(model)
        if not device_model:
            return False

        hit = False
        for candidate in (self.model, *self.aliases):
            needle = _norm(candidate)
            if needle and (needle in device_model or device_model in needle):
                hit = True
                break
        if not hit:
            return False
        if not strict_vendor:
            return True

        device_vendor = _norm(vendor)
        mine = _norm(self.vendor)
        if not device_vendor or not mine:
            # 双方有一侧读不到厂商时不做收窄：宁可多命中一次（计划页看得见），
            # 也不要因为采集失败把设备整台漏掉。
            return True
        return mine in device_vendor or device_vendor in mine

    def matches_model(
        self, *, device_type: str | None, vendor: str | None, model: str | None
    ) -> bool:
        """设备现场报告的 ``(device_type, vendor, model)`` 是否就是本型号（**只看型号串，不看 PCI**）。

        专供体检判定「某个具体型号是否真机刷过」（见 ``Repository.verified_models``）。
        与 :meth:`matches` 的关键区别是**故意不走 PCI 分支**：裸 ``vendor:device`` 声明会
        把同芯片不同板卡的型号互相吸收（如 ``9500-16i`` 声明 ``1000:00e6``、会命中上报
        ``1000:00e6:1000:4060`` 的 ``9500-8i``），而型号串能把它们分开 —— 这里要的恰恰是
        「是不是这一个型号」的精度，所以用归一化包含判定，并额外卡 ``device_type`` 与厂商。

        归一化包含同时容忍硬件上报的前后缀（``HBA 9500-8i`` ⊇ ``9500-8i``、
        ``I400GS1-1380-A`` ⊇ ``400GS1-1380-A``）。
        """
        if canonical_device_type(device_type) != self.device_type:
            return False
        device_model = _norm(model)
        if not device_model:
            return False
        # 厂商也必须对应：区分 ``TL3260-18i``（ZKTL）与 ``3260-18i``（Linkdata）这种包含式撞名。
        # 设备没报厂商时不做这一道收窄（信息不足只靠型号 + 类型，与 :meth:`matches` 同策略）。
        device_vendor = _norm(vendor)
        mine = _norm(self.vendor)
        if device_vendor and mine and not (mine in device_vendor or device_vendor in mine):
            return False
        for candidate in (self.model, *self.aliases):
            needle = _norm(candidate)
            if needle and (needle in device_model or device_model in needle):
                return True
        return False

    def to_payload(self) -> dict[str, Any]:
        """落盘用的纯字典（字段顺序即 YAML 里的顺序，人工看也顺）。"""
        payload: dict[str, Any] = {
            "model": self.model,
            "vendor": self.vendor,
        }
        # 只在**停用**时写字段：启用是常态，给每一行都加一条 ``enabled: true`` 只会把
        # 表撑长一倍、把真正需要被看见的那几行淹掉。既有行的 round-trip 因此字节不变。
        if not self.enabled:
            payload["enabled"] = False
        # 三态落盘：缺失（``None``）不写字段（既有行 round-trip 字节不变）；写了就要落盘 ——
        # 哪怕是空串（``display_vendor: ''``），否则"对客户隐藏"的意图下次读回就丢了。
        if self.display_vendor is not None:
            payload["display_vendor"] = self.display_vendor
        payload["device_type"] = self.device_type.strip().lower()
        payload["firmware_dir"] = _safe_relative(self.firmware_dir)
        if self.tool:
            payload["tool"] = self.tool
        # ``adapter`` 不再写回：实现由 ``(tool, device_type)`` 自动解析，
        # 落盘它只会制造一个"表里写 A、实际跑 B"的漂移源。
        if self.upgrade_command:
            payload["upgrade_command"] = self.upgrade_command
        # 只有**填了**才写回：空串不落一个无效键，既有行的 round-trip 字节不变。
        if self.cpld_upgrade_command:
            payload["cpld_upgrade_command"] = self.cpld_upgrade_command
        if self.aliases:
            payload["aliases"] = list(self.aliases)
        if self.pci_ids:
            payload["pci_ids"] = list(self.pci_ids)
        if self.notes:
            payload["notes"] = self.notes
        return payload

    def with_changes(self, **changes: Any) -> ProductModel:
        """返回替换了若干字段的新实例（frozen dataclass 的"编辑"写法）。"""
        from dataclasses import replace

        return replace(self, **changes)


@dataclass(frozen=True, slots=True)
class ProductCatalog:
    """整张表（不可变；增删改都返回新实例，避免界面与 Worker 共享可变状态）。"""

    products: tuple[ProductModel, ...] = ()
    source: Path | None = None
    #: 加载时发现的问题（Schema 不合法 / 目录冲突）；**不抛异常**，交给界面展示 ——
    #: 一张表里有一行写坏，不该让整个工具起不来。
    problems: tuple[str, ...] = field(default=())
    #: 本表是否来自**封存来源**（内置载荷 / 明文旁的 ``.enc``），而不是明文 YAML。
    #:
    #: 客户版（交付目录里没有 ``config/products.yaml``）恒为 ``True``，开发机恒为
    #: ``False`` —— 判据就是"明文文件在不在"（见 :mod:`firmware_manager.config_codec`）。
    #: 这里只是把那次判断随表带出来，供界面决定"要不要按客户侧口径收敛输出"：
    #: 客户版界面上不该出现真实厂商名（那正是 ``config/vendor_mask.yaml`` 的用途）。
    sealed: bool = False

    def __bool__(self) -> bool:
        return bool(self.products)

    def __len__(self) -> int:
        return len(self.products)

    def __iter__(self):
        return iter(self.products)

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(item.key for item in self.products)

    @property
    def enabled_products(self) -> tuple[ProductModel, ...]:
        """表里**启用**的行 —— 产品下拉、范围收窄、匹配都取这一份。

        与 :attr:`products` 的区分就是 :attr:`ProductModel.enabled` 那一个字段：停用的行
        仍属于这张表（目录与声明都在），只是本轮不参与。想要"整张表"的场合（厂商脱敏
        映射、固件目录归属核对）请直接用 :attr:`products`，它们问的是"这行怎么写过"，
        不是"本轮该不该管"。
        """
        return tuple(item for item in self.products if item.enabled)

    @property
    def disabled_products(self) -> tuple[ProductModel, ...]:
        """表里被 ``enabled: false`` 停用的行。

        **只能用于“排除”，绝不能用来拼文案**（用户 2026-10-15 口径：停用的产品不得在
        任何地方出现）：界面不拼这句，CLI ``--product`` 点名到停用行时也只说"不受支持"，
        与从未登记的键共用一句话 —— 把两类分开写就等于把停用名单反推出来。
        目前唯一的生产调用方是 :file:`tools/easy.py` 的仓库体检：它拿这份**目录名单**
        把不列的包筛掉（只筛不说）。数据层测试与人工排查（"表里到底哪一行被停了"）
        也可用；**不得拿它去拼任何面向用户的文案**。
        """
        return tuple(item for item in self.products if not item.enabled)

    @property
    def device_types(self) -> tuple[DeviceType, ...]:
        """本表覆盖的设备类型（扫描时按它收窄发现范围）。

        只看**启用**的行：全族停用就不该再为它探一轮厂商工具。
        """
        seen: list[DeviceType] = []
        for item in self.enabled_products:
            kind = item.type_enum
            if kind not in seen:
                seen.append(kind)
        return tuple(seen)

    def get(self, key: str) -> ProductModel | None:
        for item in self.products:
            if item.key == key:
                return item
        return None

    def labels(self) -> list[str]:
        """产品下拉用的标签列表（**只含启用行**，与 :meth:`enabled_products` 同口径）。"""
        return [item.label for item in self.enabled_products]

    def selected(self, keys: tuple[str, ...] | list[str] | set[str]) -> tuple[ProductModel, ...]:
        """按选择集取产品（保持表内顺序，与界面下拉一致）。

        本方法是"按键取行"的**原语**，不筛 :attr:`ProductModel.enabled` —— 停用与否的
        收窄在 :meth:`_pool`（:meth:`match_device` / :meth:`find_device_product` 的候选池）
        那一层做；CLI 取可用项走 :attr:`enabled_products`，停用与未登记的键在它的
        报错里同形（都叫"不受支持"），不在这里区分。
        """
        wanted = set(keys)
        return tuple(item for item in self.products if item.key in wanted)

    def _pool(self, only: tuple[str, ...] | None) -> tuple[ProductModel, ...]:
        """设备匹配的**候选池**：可选的范围收窄 + 启用门控（单一实现，两个入口共用）。

        停用的行永远进不了候选池 —— 这里**没有**"把停用行也放进来"的开关：
        以前它为设备页那一句措辞（区分"停用"与"未登记"）而开，而那句解释已按
        用户 2026-10-15 口径取消；留着就是一个能绕过停用的口子。
        """
        products = self.products if only is None else self.selected(only)
        return tuple(item for item in products if item.enabled)

    def match_device(
        self,
        *,
        vendor: str | None,
        model: str | None,
        pci_vendor_id: str | None = None,
        pci_device_id: str | None = None,
        subsystem_vendor_id: str | None = None,
        subsystem_device_id: str | None = None,
    ) -> ProductModel | None:
        """设备 → 命中的产品（多命中时取表内更靠前的一条，并在 :meth:`problems` 里告警）。

        与 :meth:`find_device_product` 的分工：本方法在**整张表**范围内找，不受
        "界面选中集"收窄；范围收窄那一层由后者负责。

        只看**启用**的行（见 :meth:`_pool`）。
        """
        for item in self._pool(None):
            if item.matches(
                vendor=vendor,
                model=model,
                pci_vendor_id=pci_vendor_id,
                pci_device_id=pci_device_id,
                subsystem_vendor_id=subsystem_vendor_id,
                subsystem_device_id=subsystem_device_id,
            ):
                return item
        return None

    def find_device_product(
        self,
        *,
        vendor: str | None,
        model: str | None,
        only: tuple[str, ...] | None = None,
        pci_vendor_id: str | None = None,
        pci_device_id: str | None = None,
        subsystem_vendor_id: str | None = None,
        subsystem_device_id: str | None = None,
    ) -> ProductModel | None:
        """只在 ``only``（选中的产品键）范围内匹配设备 —— 扫描/计划的范围收窄点。

        匹配顺序：

        1. **PCI ID**（最可靠，尤其 lspci 只读发现型号名对不上时）：在全部命中里取
           :meth:`ProductModel.pci_match_level` **最高**的那条，同分取表内更靠前的。
           带子系统的声明（4 分）盖过只有 ``vendor:device`` 的声明（2 分）；子系统
           **冲突**的行直接出局 —— 这正是 9560-16i / 9560-8i 这种"同
           ``vendor:device`` 不同板卡"能分开的原因。
        2. **型号字符串**两轮兜底（"型号 + 厂商" → 只看型号）：第一轮解决同型号跨
           厂商的撞名，末轮兜住厂商读不到 / 报成别家（LSI vs broadcom）的现场常态。

        两轮顺序不可颠倒：型号串会被 OEM 改写，PCI ID 不会。

        ``subsystem_*`` 从设备侧传进来（Adapter 采集的 ``Subsystem Vendor/Device Id``）。
        不传就退化成只看 ``vendor:device``：能分的时候分，分不了时按表内顺序 ——
        不会比改动前更差。

        **``enabled: false`` 的行不进来**（见 :meth:`_pool`）：停用的型号匹配不到
        固件，也就永远不该变成一条升级条目。
        """
        pool = self._pool(only)
        if pci_vendor_id and pci_device_id:
            best: ProductModel | None = None
            best_level = 0
            for item in pool:
                level = item.pci_match_level(
                    pci_vendor_id=pci_vendor_id,
                    pci_device_id=pci_device_id,
                    subsystem_vendor_id=subsystem_vendor_id,
                    subsystem_device_id=subsystem_device_id,
                )
                # ``>`` 而不是 ``>=``：同分保持**表内顺序**（先出现的胜出），
                # 与"分组内相对顺序不可随意打乱"的表约定一致。
                if level > best_level:
                    best, best_level = item, level
            if best is not None:
                return best
        for strict in (True, False):
            for item in pool:
                if item.matches(
                    vendor=vendor,
                    model=model,
                    strict_vendor=strict,
                    subsystem_vendor_id=subsystem_vendor_id,
                    subsystem_device_id=subsystem_device_id,
                ):
                    return item
        return None

    def with_product(self, product: ProductModel) -> ProductCatalog:
        """新增或覆盖一行（按 :attr:`ProductModel.key`）。"""
        rest = [item for item in self.products if item.key != product.key]
        rest.append(product)
        rest.sort(key=lambda item: (item.device_type, _norm(item.vendor), _norm(item.model)))
        return ProductCatalog(
            products=tuple(rest), source=self.source, problems=self.problems, sealed=self.sealed
        )

    def without(self, key: str) -> ProductCatalog:
        return ProductCatalog(
            products=tuple(item for item in self.products if item.key != key),
            source=self.source,
            problems=self.problems,
            sealed=self.sealed,
        )


# ====================================================================== #
# 路径
# ====================================================================== #
def catalog_path_for(settings_path: str | Path | None) -> Path:
    """由 ``settings.yaml`` 的位置推出配置表路径（``<其父目录>/products.yaml``）。

    放在 ``config/`` 而不是仓库根：它和 ``settings.yaml`` 同属"主控侧配置"，
    一起备份、一起迁移，用户也不用记第二个位置。
    """
    if settings_path is None:
        return Path(DEFAULT_CATALOG_RELATIVE)
    return Path(settings_path).expanduser().parent / "products.yaml"


def default_catalog_path() -> Path:
    """无 settings 时的兜底路径（相对当前工作目录）。"""
    return Path(DEFAULT_CATALOG_RELATIVE)


# ====================================================================== #
# 读写
# ====================================================================== #
#: 设备类型的展示名（仅用于 products.yaml 里的分组分隔线注释；缺失则退回大写原值）。
_DEVICE_TYPE_LABELS: Final[dict[str, str]] = {
    "raid": "RAID 控制器",
    "hba": "HBA / IT 直通卡",
    "nic": "网卡",
    "switch": "PCIe switch",
    "ib": "InfiniBand 网卡",
}


#: ``products.yaml`` 的文件头注释（与手工编辑的那份保持同一份文本）。
_CATALOG_HEADER: Final[str] = (
    "# =============================================================================\n"
    "# 产品型号配置表（FirmwareManager）\n"
    "# =============================================================================\n"
    "# 这张表回答两个问题：\n"
    "#   1) 现场有哪些已知产品型号（界面上「选择产品型号」的下拉就是它）；\n"
    "#   2) 每个型号的固件放在固件仓库的哪个目录（上传固件时自动落到这里）。\n"
    "#\n"
    "# firmware_dir 是**相对固件仓库根**的路径，固件仓库根 = 含 MANIFESTS.sha256\n"
    "# 的那个目录（默认 firmware/）。上传的 .bin 会落到 <仓库根>/<firmware_dir>/<版本>/。\n"
    "#\n"
    "# 这张表**只由人工编辑本文件维护**，GUI 不提供编辑入口：\n"
    "#   - 新增支持的型号：在 products: 下加一行（model / vendor / device_type /\n"
    "#     firmware_dir 必填；tool / display_vendor / adapter / pci_ids / upgrade_command 可选）；\n"
    "#   - 下线某型号：删掉它那几行；只是**本轮不想管它**则写 enabled: false（见下）。\n"
    "# enabled（可选，缺省等于 true）是「长期停用」的一等字段：写 enabled: false 后\n"
    "#   本行仍留在表里（目录、工具、PCI 身份都不丢），但产品下拉不再出现它，扫到的设备\n"
    "#   也不会被反查成该型号 —— 设备页把它归入「未在册」默认隐藏（勾「显示未登记设备」\n"
    "#   可看回来），CLI --product 点名它也只说「不受支持」—— 与一个从未写进表里的键\n"
    '#   共用同一句话。界面与命令行都不提"停用"这件事，想知道表里哪一行被停了只能读本文件。\n'
    "#   要停用请用这个字段，**不要用 # 把整行注释掉**：本表会被工具整体重写（PCI 回填、\n"
    "#   上传固件关联工具），任何一次重写都会把 # 注释行永久抹掉 —— 停用会悄悄失效。\n"
    "# display_vendor（可选）是客户可见的厂商展示名，界面（产品下拉 / 型号表 / 扫描设备\n"
    "#   的厂商型号列 / 固件目录列里那一段厂商名）都按它洗，真实 vendor 仍留在本行供身份\n"
    "#   与匹配，只洗显示、不改内部逻辑，也不改 firmware_dir 的实际落盘路径。三态：\n"
    "#   写了中性名＝显示中性名；只写 display_vendor:（留空）＝客户侧不显示厂商名；\n"
    "#   整行不写该字段＝照常显示真实厂商名。\n"
    "# pci_ids 是该型号的 PCI 身份，可带**子系统**：\n"
    "#   - 1000:10e2                  （vendor:device）\n"
    "#   - 1000:10e2:1000:4010        （vendor:device:subvendor:subdevice）\n"
    "# **同一个 vendor:device 有多个型号时必须写子系统**，否则两张卡只能靠表内\n"
    "# 先后决定归属（如 Broadcom 9560-16i 与 9560-8i 都是 1000:10e2）。\n"
    "# 子系统值可由「检查固件仓库」自动从 Manifest 的 identity.pci 回填。\n"
    "# upgrade_command 是该型号的刷写命令模板（如 ps3cli /c{c_index} download\n"
    "# file={remote_fw} ResetNow）：写了它，执行期用它拼 flash 命令；没写则用\n"
    "# Adapter 代码里的内置模板。只允许 {c_index} / {remote_fw} / {device_bdf} 三个\n"
    "# 占位符（{device_bdf} 供按设备 BDF 寻址的 CLI，如 sxe2cli -d 0000:27:00.0），\n"
    "# 且首 token 的可执行名要等于本行 tool（不对得上就当坏行跳过，不猜）。\n"
    "# cpld_upgrade_command 是**CPLD 组件**的刷写命令模板（如 ps3cli /c{c_index} download\n"
    "# cpld file={remote_fw}）：与 upgrade_command **完全同构** —— 同样人工编辑、同样过\n"
    "# 三道自证、同样要求可执行名等于本行 tool；没写则用 Adapter 代码里的 CPLD 内置模板。\n"
    "# 它是**独立的一个键**而不是复用 upgrade_command：两个组件刷的是两份不同镜像、\n"
    "# 不同子命令，共用一键必然把其中一个刷错（fwtype 选错会把固件刷进 CPLD 区，不可逆）。\n"
    "# 工具**不会自动增删本表的行**：删掉某型号的最后一个固件版本，那一行仍然留着\n"
    "# （型号仍被支持，只是暂时没有可刷的固件）。\n"
    "# 本表按**设备类型分组**（RAID → HBA → NIC → PCIe switch → IB），组间用 ====== 分隔线\n"
    "# 划开，行序即分组序。分组只动行块的位置、不改组内相对顺序 —— PCI 同分判定\n"
    '# 靠"表内靠前先胜"（见上），组内顺序不可随意打乱。\n'
    "# 改完保存即可，下次打开界面生效（上一版会自动备份成 products.yaml.bak）。\n"
    "# =============================================================================\n"
)


def _register_vendor_vocabulary(vendors: Iterable[str]) -> None:
    """把产品表的 ``vendor`` 列交给解析层补词（懒导入：catalog 不依赖 adapters）。"""
    from .adapters.parsing import register_catalog_vendors

    register_catalog_vendors(vendors)


def _embedded_products_text() -> str | None:
    """内置产品型号配置表载荷；**生成物缺失时返回 ``None``**（退回改动前的行为）。

    刻意用 try/except 而不是硬 import：``_embedded_config`` 是**生成物**
    （``packaging/embed_config.py`` 产出）。在还没跑过生成器的干净检出里它可能不存在，
    那时应当退回"没有这份配置"的既有行为，而不是让整个工具起不来。
    """
    try:
        from ._embedded_config import products_text
    except ImportError:  # pragma: no cover - 只在生成物缺失的检出里走到
        return None
    return products_text()


def load_catalog(path: str | Path, *, allow_embedded: bool = True) -> ProductCatalog:
    """读配置表。**哪里都没有返回空表**（不是错误：首次启动就是空的，随后播种）。

    读取顺序是「**明文 → 密文 → 内置载荷**」，由
    :func:`firmware_manager.config_codec.read_config_text` 统一实现：

    * 开发机永远命中第一级 —— 仓库里那份 ``config/products.yaml`` 一直在，行为与
      引入封存机制之前**逐字一致**（照旧可以手改 YAML）；
    * 客户机的交付目录里没有明文，于是命中内置载荷（出厂表）；
    * 客户机上工具自己写出来的那份落在 ``products.yaml.enc`` 一侧，见 :func:`save_catalog`。

    ``allow_embedded=False`` 用于"这里只关心磁盘上写了什么"的场合（测试与诊断）。

    单行写坏只跳过该行并记入 ``problems`` —— 让整张表失效等于把用户锁在门外，
    而其中 90% 的行是好的。
    """
    source = Path(path)
    found = read_config_text(
        source,
        embedded=_embedded_products_text() if is_own_config(source) else None,
        allow_embedded=allow_embedded,
    )
    if found is None:
        return ProductCatalog(products=(), source=source, problems=())

    problems: list[str] = []
    try:
        data: Any = yaml.safe_load(found.text)
    except yaml.YAMLError as exc:
        return ProductCatalog(
            products=(), source=source, problems=(f"配置表解析失败：{exc}",), sealed=found.sealed
        )

    if data is None:
        return ProductCatalog(products=(), source=source, problems=(), sealed=found.sealed)
    if not isinstance(data, dict):
        return ProductCatalog(
            products=(),
            source=source,
            problems=(f"配置表顶层必须是映射（对象），实得 {type(data).__name__}",),
            sealed=found.sealed,
        )

    declared = data.get("version", CATALOG_VERSION)
    if declared != CATALOG_VERSION:
        problems.append(
            f"配置表 version={declared!r} 与当前支持的 {CATALOG_VERSION} 不一致，"
            "已按当前版本尽力解析（请核对后手工修正）"
        )

    raw_products = data.get("products") or []
    if not isinstance(raw_products, list):
        problems.append("products 必须是列表")
        raw_products = []

    products: list[ProductModel] = []
    seen: dict[str, int] = {}
    for index, raw in enumerate(raw_products, start=1):
        if not isinstance(raw, dict):
            problems.append(f"第 {index} 行不是映射，已跳过")
            continue
        enabled, enabled_problem = _read_enabled(raw)
        try:
            product = ProductModel(
                model=str(raw.get("model") or "").strip(),
                vendor=str(raw.get("vendor") or "").strip(),
                display_vendor=_read_display_vendor(raw),
                device_type=str(raw.get("device_type") or "").strip().lower(),
                firmware_dir=_safe_relative(str(raw.get("firmware_dir") or "")),
                tool=str(raw.get("tool") or "").strip(),
                adapter=str(raw.get("adapter") or "").strip(),
                aliases=tuple(
                    str(item).strip() for item in (raw.get("aliases") or []) if str(item).strip()
                ),
                pci_ids=tuple(
                    str(item).strip() for item in (raw.get("pci_ids") or []) if str(item).strip()
                ),
                upgrade_command=str(raw.get("upgrade_command") or "").strip(),
                # CPLD 组件的刷写命令（可选覆盖，2026-10-16 接通）：读不出它就等于
                # 现场在表里怎么填都不生效 —— 命令会静默走 Adapter 内置模板。
                cpld_upgrade_command=str(raw.get("cpld_upgrade_command") or "").strip(),
                notes=str(raw.get("notes") or "").strip(),
                enabled=enabled,
            )
        except (ValueError, TypeError) as exc:
            problems.append(f"第 {index} 行不合法，已跳过：{exc}")
            continue
        # ``enabled`` 写成认不出的值：已按 fail-open 当启用处理，但这句必须说出来 ——
        # 否则用户以为自已已经停掉了那个型号，实际它下次扫描依旧会出现在设备页。
        if enabled_problem:
            problems.append(f"{product.vendor} {product.model}：{enabled_problem}")
        # ``adapter:`` 已废弃（实现按 ``(tool, device_type)`` 自动解析）。写着且与
        # 解析结果矛盾时必须报出来 —— 静默忽略等于让"表里写 A、实际跑 B"这种事
        # 永远查不出来，而它正是"改了命令却不生效"这类反馈的根因。
        # 但**停用的行不说**：那一行本轮根本不执行，写错了也不会有"实际跑 B"，
        # 而这条 problem 会把型号名字打进日志 —— 停用的产品在任何地方都不该再出现
        # （用户 2026-10-15 口径）。改回 true 后，下一轮读表就会照常报出来。
        declared_adapter = str(raw.get("adapter") or "").strip()
        if (
            declared_adapter
            and product.enabled
            and product.resolved_adapter
            and declared_adapter != product.resolved_adapter
        ):
            problems.append(
                f"{product.vendor} {product.model}：adapter 字段写的是 {declared_adapter}，"
                f"但按 tool={product.tool!r} + device_type={product.device_type!r} "
                f"解析出来的是 {product.resolved_adapter} —— 实际会按后者执行，"
                "请删掉 adapter 字段（已无需逐行点名实现）"
            )
        if product.key in seen:
            problems.append(
                f"第 {index} 行与第 {seen[product.key]} 行重复（{product.vendor} {product.model}），"
                "已保留先出现的那条"
            )
            continue
        seen[product.key] = index
        products.append(product)

    _register_vendor_vocabulary(product.vendor for product in products)
    return ProductCatalog(
        products=tuple(products), source=source, problems=tuple(problems), sealed=found.sealed
    )


def save_catalog(path: str | Path, catalog: ProductCatalog | list[ProductModel]) -> Path:
    """写配置表（原子落盘 + 存在则先备份 ``.bak``）。

    **落点由"明文文件在不在"决定**（:func:`firmware_manager.config_codec.write_target`）：
    明文在 → 就地更新明文（开发 / 运维布局，与改动前一致）；明文不在 → 写
    ``products.yaml.enc``（客户封存布局）。

    这条规则是"客户机绝不再落明文"的**唯一实现点**，覆盖所有现存写路径
    （上传厂商工具后的 ``tool`` 关联、PCI 回填、首次播种）。它不需要构建开关 ——
    忘了加开关就会漏一份明文出去，而"不需要记性"正是这条规则的价值。

    原子写：界面里"点保存"与 Worker 读取可能同时发生，半截 YAML 会被解析成
    "表是空的"并静默清空用户的选择集。

    落盘格式与人工维护的约定一致（见 :data:`_CATALOG_HEADER`）：按 ``device_type``
    **稳定分组**（组内保持传入顺序，不打乱"表内靠前先胜"的 PCI 同分判定），
    组间插入 ``====== 分隔线 + ▼ 类型`` 注释 —— PCI 回填等自动重写不能把
    手工维护的分组可读性洗成一大块无注释的文本。
    """
    target = Path(path)
    products = catalog.products if isinstance(catalog, ProductCatalog) else tuple(catalog)
    target.parent.mkdir(parents=True, exist_ok=True)

    # 只有**本程序自己的**配置表才走"没有明文就写密文"；用户指定的别处路径照旧写明文
    # （那是他的文件，把它悄悄变成 .enc 只会让人找不到自己刚存的东西）。
    dest = write_target(target) if is_own_config(target) else target
    sealed = dest != target
    if dest.is_file():
        shutil.copy2(dest, dest.with_suffix(dest.suffix + ".bak"))

    # 稳定分组：按首次出现顺序排类型，组内顺序不变（只动行块位置、不改相对序）。
    type_order = list(dict.fromkeys(item.device_type.strip().lower() for item in products))
    ordered = sorted(products, key=lambda item: type_order.index(item.device_type.strip().lower()))
    lines: list[str] = []
    previous_type: str | None = None
    for item in ordered:
        kind = item.device_type.strip().lower()
        if kind != previous_type:
            count = sum(1 for p in ordered if p.device_type.strip().lower() == kind)
            label = _DEVICE_TYPE_LABELS.get(kind, "")
            title = kind.upper() + (f"（{label}）" if label else "")
            lines.append("# " + "=" * 66)
            lines.append(f"# ▼ {title} · {count} 个型号")
            lines.append("# " + "=" * 66)
            previous_type = kind
        body = yaml.safe_dump(
            [item.to_payload()],
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
        lines.extend(body.rstrip("\n").split("\n"))

    text = _CATALOG_HEADER + "version: 1\nproducts:\n" + "\n".join(lines) + "\n"
    # 封存布局下整份表（含表头注释）一起编码 —— 注释里写着 ``enabled`` / ``display_vendor``
    # 的用法，那句"想知道表里哪一行被停了只能读本文件"本身就是机制泄露。
    payload = encode_payload(text) if sealed else text
    tmp = dest.with_name(f".{dest.name}.tmp")
    try:
        # ``newline=""``：配置表按 LF 落盘，跨平台字节一致（见仓库根 .gitattributes）
        tmp.write_text(payload, encoding="utf-8", newline="")
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


# ====================================================================== #
# 与固件仓库联动
# ====================================================================== #
def versions_of(root: str | Path, product: ProductModel) -> tuple[str, ...]:
    """该产品目录下**已入库**的版本（有 ``manifest.yaml`` 的子目录），按版本**倒序**。

    倒序是刻意的：界面上最想选的通常是刚上传的最新版本，让它排在第一个。

    排序必须用 :func:`~firmware_manager.versioning.version_compare`（§2.3 硬约束，
    禁止字符串比较）—— 否则 ``9.50`` 会排在 ``10.0`` 前面，用户选"第一个"就选错了版本。
    不可解析的版本串不丢弃（它们仍是仓库里真实存在的目录），**稳定地排在能解析的之后**。

    :func:`_compare_versions` 直接产出目标顺序（可解析的语义降序在前、不可解析在后），
    故这里**不得**再叠加 ``reverse=True`` —— 那会把"可解析在前"翻转成"不可解析排最前"，
    与本节语义相反（CPLD ``V18`` 这类目录正是被它顶到首位的）。
    """
    base = Path(root) / _safe_relative(product.firmware_dir)
    if not base.is_dir():
        return ()
    found = [
        child.name
        for child in base.iterdir()
        if child.is_dir() and (child / MANIFEST_FILE_NAME).is_file()
    ]
    # 比较器自身即降序语义；若再传 reverse=True 会把"可解析在前"反转成"不可解析排最前"。
    return tuple(sorted(found, key=cmp_to_key(_compare_versions)))


def _compare_versions(left: str, right: str) -> int:
    """版本比较器：**直接定义** :func:`versions_of` 的输出顺序（§2.3 硬约束：**禁止字符串比较**）。

    可解析的两个按 :func:`~firmware_manager.versioning.version_compare` 的**逆序**比
    （即语义降序 —— 版本越高，比较值越小、越靠前）；
    一侧不可解析时，可解析的排前面（不可解析的仍是仓库里真实存在的目录，
    只是没法参与语义排序）；两侧都不可解析才退回字典序 —— 纯粹为了让顺序**稳定**，
    不用于任何判定。

    本函数已含降序语义，调用方（:func:`versions_of`）只能用
    ``sorted(found, key=cmp_to_key(_compare_versions))``，**不能再加 reverse=True**。
    """
    from .versioning import is_parsable_version, version_compare

    left_ok = is_parsable_version(left)
    right_ok = is_parsable_version(right)
    if left_ok and right_ok:
        order = version_compare(left, right).order
        # 取反：version_compare 是升序，这里要的是降序（新版本排前）。
        return 0 if order is None else -order
    if left_ok != right_ok:
        return -1 if left_ok else 1
    return (left > right) - (left < right)


def product_from_manifest(manifest: Any, *, root: str | Path) -> ProductModel:
    """由已入库的 ``Manifest`` 反推一行产品配置（"从固件仓库导入"用）。

    Manifest 的 ``identity.pci`` 声明了子系统（``subvendor`` / ``subdevice``）时
    **一并带进 ``pci_ids``**：同一 ``vendor:device`` 的多个型号（8i / 16i）只有靠它
    才分得开，丢掉等于把固件包里已经写好的区分信息浪费掉。
    """
    manifest_path = Path(getattr(manifest, "source_path", "") or "")
    rel_dir = ""
    if manifest_path.name == MANIFEST_FILE_NAME:
        try:
            rel_dir = str(manifest_path.parent.parent.relative_to(Path(root))).replace("\\", "/")
        except ValueError:  # pragma: no cover - manifest 不在仓库内
            rel_dir = ""
    models = tuple(getattr(manifest.identity, "models", ()) or ())
    upgrade = getattr(manifest, "upgrade", None)
    pci = tuple(getattr(getattr(manifest, "identity", None), "pci", ()) or ())
    pci_ids = tuple(
        joined
        for joined in (
            _pci_join(
                getattr(p, "vendor", None),
                getattr(p, "device", None),
                getattr(p, "subvendor", None),
                getattr(p, "subdevice", None),
            )
            for p in pci
        )
        if joined is not None
    )
    return ProductModel(
        model=str(models[0]) if models else str(getattr(manifest, "model", "") or ""),
        vendor=str(getattr(manifest, "vendor", "") or ""),
        device_type=str(getattr(getattr(manifest, "device_type", ""), "value", "") or ""),
        firmware_dir=rel_dir or "unknown",
        tool=str(getattr(upgrade, "tool", "") or ""),
        adapter=str(getattr(manifest, "adapter", "") or ""),
        aliases=tuple(str(item) for item in models[1:]),
        pci_ids=pci_ids,
    )


@dataclass(frozen=True, slots=True)
class SyncResult:
    """「固件被删之后」的同步结果（供界面记一行日志，别悄悄改了文件不吭声）。"""

    #: 从 ``MANIFESTS.sha256`` 里剔除的失效登记（磁盘上已没了的 manifest）
    pruned_manifests: tuple[str, ...] = ()
    #: 从 manifest ``identity.pci`` 自动回填了 ``pci_ids`` 的产品型号
    pci_backfilled: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.pruned_manifests or self.pci_backfilled)


def _norm_dir(raw: str) -> str:
    """目录归一（去掉首尾斜杠、反斜杠转正斜杠）—— 配置表里写 ``raid/x`` 还是
    ``./raid/x`` 都得能跟清单里的相对路径对上。"""
    text = str(raw or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.strip("/")


def _merge_pci_declaration(existing: list[str], declared: str) -> list[str]:
    """把一条 manifest 声明并入 ``existing`` 的 ``pci_ids``（返回新列表，不改原对象）。

    两条规则：

    * **同一 ``vendor:device`` 只留最精确的一条**：表里原先手填/回填的
      ``1000:10e2``，在 manifest 声明了 ``1000:10e2:1000:4010`` 之后必须被
      **替换**掉。留着那条两段式的会让"子系统冲突"判定失效 —— 它是兜底声明，
      会把本该判给 8i 的卡重新抢回 16i。这是"同 ID 不同型号能分开"的前提。
    * **不同 ``vendor:device`` 只追加**：表里手工补的、manifest 没声明的 ID
      不会被抹掉（沿用"只追加不清空"的保守口径）。
    """
    parts = _pci_parts(declared)
    if parts is None:  # pragma: no cover - manifest 侧已保证 4 位十六进制
        return existing
    key = (parts[0], parts[1])
    declared_spec = _pci_specificity(declared)
    for index, current in enumerate(existing):
        current_parts = _pci_parts(current)
        if current_parts is None or (current_parts[0], current_parts[1]) != key:
            continue
        if declared_spec > _pci_specificity(current):
            merged = list(existing)
            merged[index] = declared
            return merged
        return existing  # 已有同级或更精确的声明：保持不动（手填的不被覆盖）
    return [*existing, declared]


def backfill_pci_ids(
    path: str | Path,
    root: str | Path,
    *,
    settings: Any = None,
    manifests: tuple[Any, ...] | list[Any] | None = None,
) -> tuple[str, ...]:
    """把仓库 manifest 声明的 ``identity.pci`` 自动回填进 ``products.yaml`` 的 ``pci_ids``。

    **方向是单向的：manifest → 配置表**。manifest 是固件包自带的身份声明（版本、
    PCI ID、回滚能力都以它为准），配置表只是派生的工作区视图；反方向（把表里
    手填的 ID 写回 manifest）会改动已入库固件的元数据并令 ``MANIFESTS.sha256``
    哈希失效，等于伪造厂商声明 —— 不做。

    两条保守规则：
    * **同一 ``vendor:device`` 只留最精确的一条**：manifest 声明了子系统时，
      表里那条两段式的会被替换成四段式（见 :func:`_merge_pci_declaration`）；
    * **不同 ``vendor:device`` 只追加不清空**：表里手工补的、manifest 没声明的 ID
      不会被抹掉；
    * **无变化不写盘**：幂等，每次重载都跑也不会有多余的磁盘写入与 .bak 备份。

    返回被回填的型号标签（**只含启用的行**，理由见下方循环里的注释）。
    ``manifests`` 可由调用方传入（避免重复 load_all）。
    """
    base = Path(root)
    catalog = load_catalog(path)
    if not catalog or not base.is_dir():
        return ()

    if manifests is None:
        from .firmware_repo import FirmwareRepository

        try:
            manifests = list(FirmwareRepository(base, settings=settings).load_all())
        except Exception:
            return ()

    #: 产品目录 → manifest 声明的 PCI ID 集合（含子系统；同型号多版本取并集）。
    declared: dict[str, list[str]] = {}
    for manifest in manifests:
        manifest_path = Path(str(getattr(manifest, "source_path", "") or ""))
        if manifest_path.name != MANIFEST_FILE_NAME:
            continue
        try:
            rel_dir = str(manifest_path.parent.parent.relative_to(base)).replace("\\", "/")
        except ValueError:  # pragma: no cover - manifest 不在仓库内
            continue
        bucket = declared.setdefault(_norm_dir(rel_dir), [])
        for pci in getattr(getattr(manifest, "identity", None), "pci", ()) or ():
            pid = _pci_join(
                getattr(pci, "vendor", None),
                getattr(pci, "device", None),
                getattr(pci, "subvendor", None),
                getattr(pci, "subdevice", None),
            )
            if pid and pid not in bucket:
                bucket.append(pid)
    if not declared:
        return ()

    rows: list[ProductModel] = []
    changed = False
    updated: list[str] = []
    for item in catalog.products:
        merged = list(item.pci_ids)
        for pid in declared.get(_norm_dir(item.firmware_dir), ()):
            merged = _merge_pci_declaration(merged, pid)
        if merged != list(item.pci_ids):
            rows.append(item.with_changes(pci_ids=tuple(merged)))
            changed = True
            # 停用行**照样回填**（数据不能烂在表里：改回 true 时 PCI 身份还得是对的），
            # 但不进这份名单 —— 它的唯一去处是界面那句「已自动同步 PCI ID：{型号…}」，
            # 把停用的产品名字原样列进启动日志（用户 2026-10-15 口径：停用的产品
            # 在任何地方都不该再出现，包括它的名字）。
            if item.enabled:
                updated.append(item.label)
        else:
            rows.append(item)
    if changed:
        save_catalog(path, rows)
    return tuple(updated)


def sync_after_deletion(path: str | Path, root: str | Path, *, settings: Any = None) -> SyncResult:
    """固件被删之后的一次性同步：**修仓库清单，再补 PCI 身份**。

    ``products.yaml`` **不在这里改**（V1.8）：这张表是"支持哪些型号"的唯一权威，
    只由人工编辑 YAML 维护。删掉某型号的最后一个固件版本，**不会**把该行从表里
    带走 —— 那条型号仍然是被支持的，只是暂时没有可刷的固件；要下线它，手工删行。

    顺序上先修清单再补 PCI：仓库能否加载取决于 ``MANIFESTS.sha256`` 是否已同步，
    而 :func:`backfill_pci_ids` 要先把仓库加载起来才能读到 manifest 的声明。

    任何一步失败都不抛出：同步是"顺手做的家务"，失败最多是下次再来一遍，
    不该让界面起不来。
    """
    from .firmware_repo import FirmwareRepository

    base = Path(root)
    pruned: tuple[str, ...] = ()
    if base.is_dir():
        try:
            pruned = FirmwareRepository(base, settings=settings).heal_index()
        except Exception:
            pruned = ()

    # 与"有没有删固件"无关：manifest 新声明了 PCI 身份也要回填进配置表，
    # 幂等且无变化不写盘（见 :func:`backfill_pci_ids`）。
    pci_backfilled: tuple[str, ...] = ()
    if base.is_dir():
        try:
            pci_backfilled = backfill_pci_ids(path, base, settings=settings)
        except Exception:
            pci_backfilled = ()
    return SyncResult(
        pruned_manifests=pruned,
        pci_backfilled=pci_backfilled,
    )


def seed_from_repository(root: str | Path, *, settings: Any = None) -> ProductCatalog:
    """扫描固件仓库，把已入库的型号汇总成一张表（首次启动的播种，也供"一键导入"）。

    按 ``firmware_dir`` 去重：同一型号的多个版本目录只产出一行（版本由
    :func:`versions_of` 现算，不写进表里 —— 写进去就会在新增版本后过期）。
    """
    from .firmware_repo import FirmwareRepository

    base = Path(root)
    seen: dict[str, ProductModel] = {}
    if not base.is_dir():
        return ProductCatalog(products=(), source=None)

    try:
        manifests = list(FirmwareRepository(base, settings=settings).load_all())
    except Exception:
        return ProductCatalog(products=(), source=None)

    for manifest in manifests:
        try:
            product = product_from_manifest(manifest, root=base)
        except (ValueError, TypeError):
            continue
        if not product.model or product.firmware_dir == "unknown":
            continue
        seen.setdefault(product.key, product)

    products = sorted(
        seen.values(), key=lambda item: (item.device_type, _norm(item.vendor), _norm(item.model))
    )
    return ProductCatalog(products=tuple(products), source=None)
