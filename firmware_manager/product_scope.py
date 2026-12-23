"""按「产品型号配置表」收窄设备范围（CLI 与 GUI 共用）。

GUI 的「① 扫描设备 / ② 生成计划 / 批量能力预检 / ③ 固件及工具传送」四处
共用同一份"选中产品 → 设备范围"的口径。本模块把那几处口径固化下来，
CLI 的 ``scan`` / ``plan`` / ``distribute`` 走同一份实现 ——
两边各写一份时，"预检说 12 台、实际刷了 14 台"这类偏差迟早出现，
而它比不预检更误导人（§11.3）。

**本模块只做纯计算**：不建连、不写盘、不碰 SQLite。产品表由调用方
（:func:`~firmware_manager.catalog.load_catalog`）加载后传进来，
固件仓库由调用方传 :class:`~firmware_manager.firmware_repo.repository.FirmwareRepository`。

与 CLI 侧 ``--include/--exclude`` 的**通用键**过滤的分工：那一层由
:func:`~firmware_manager.cli.common.parse_scope` 解析、``cli.plan._in_scope`` 运行时判定
（host / device_type / vendor / model / controller / pci_address），本模块实现的是
**按产品表点名**的收窄 —— 两者是两级范围选择里的不同层，不能互相替代（§11.3）。
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .catalog import ProductCatalog, ProductModel
from .constants import MANIFEST_FILE_NAME, ErrorCode

__all__ = [
    "CONNECT_ERROR_CODES",
    "ScanNarrowing",
    "VendorLogMask",
    "build_vendor_log_mask",
    "compile_vendor_log_mask",
    "device_scope_row",
    "display_label",
    "filter_rows_by_products",
    "index_by_source",
    "manifest_of_product",
    "mask_display_label",
    "mask_vendor_names",
    "matched_product_of_row",
    "product_label_of_row",
    "product_of_row",
    "product_aware_label",
    "scan_failure_is_unreachable",
    "scan_narrowing",
    "split_unregistered_rows",
    "tool_priming_needed",
    "unreachable_host_ids",
    "version_plan_of",
]

#: 「这台机器压根没连上」的错误码集合（SSH 层报出的连接 / 认证类失败）。
#:
#: 只有这几类才算"不可达"：``error_code`` 由连接层给出，与"连上了但没认出设备"
#: 是两回事 —— 后者库内的设备反映的是**当前**真实状态，不该被剔除
#: （见 :func:`unreachable_host_ids` 的说明）。
CONNECT_ERROR_CODES: frozenset[str] = frozenset(
    {"SSH_CONNECT_FAILED", "SSH_DISCONNECTED", "AUTH_FAILED"}
)


def display_label(vendor: str | None, model: str | None) -> str:
    """产品型号的**展示口径**：厂商 + 型号（``Linkdata 3260-10i``）。

    口径统一在这里一次：执行页的「产品型号」列、升级 Job 页的「设备」列、
    设备页的「厂商 / 型号」列都走它。以前执行页只给型号名（``3260-10i``），
    而现场是照着厂商给的清单念「Linkdata 2230-18i」来找的 —— 少个厂商就对不上。

    型号串里**已经带厂商前缀**时不重复（设备常上报 ``Broadcom MegaRAID 9440-8i``，
    直接拼会变成 ``Broadcom Broadcom MegaRAID …``）。
    """
    vendor = str(vendor or "").strip()
    model = str(model or "").strip()
    if not vendor:
        return model
    if not model:
        return vendor
    if model.lower().startswith(vendor.lower()):
        return model
    return f"{vendor} {model}"


def product_aware_label(
    product: ProductModel | None, *, row_vendor: str | None, row_model: str | None
) -> str:
    """「厂商 / 型号」展示名：命中产品时按产品表的 ``display_vendor`` 洗厂商名。

    扫描设备表、执行页、CLI ``scan`` 的厂商型号列都拿硬件自报的 ``row_vendor`` 直接拼，
    而**硬件自报厂商不受 ``display_vendor`` 控制** —— 若某型号配了"对客户隐藏厂商名"，
    这条链路会把真名漏回去。本函数在"命中产品"时把厂商换成产品口径：

    * 命中产品**且该产品配了** ``display_vendor``（字段存在，哪怕留空）→ 用
      :attr:`~ProductModel.vendor_display` 替掉硬件自报厂商：中性名就显中性名，
      留空就**不显厂商名**（只剩型号）；
    * 命中产品但**没配** ``display_vendor``（字段缺失）→ 沿用设备自报厂商（既有口径不变，
      设备上报的厂商往往比表里更贴近现场）；
    * 没命中产品 → 用设备自报的厂商 / 型号。

    型号始终优先取产品表口径（命中时），与 :func:`product_label_of_row` 一致。
    """
    if product is not None:
        model = product.model
        vendor = product.vendor_display if product.display_vendor is not None else row_vendor
    else:
        model = row_model
        vendor = row_vendor
    return display_label(vendor, model)


def _strip_vendor_from_model(model: str | None, vendor: str | None) -> str:
    """从设备自报型号里去掉**真实厂商名**那段（大小写不敏感、按整词）。

    设备常把厂商名烙进型号串（lspci 未走 PCI 目录定名时 ``model="Sugon 400GS1-1380-A"``），
    光把厂商字段洗成中性名/隐藏还不够 —— 型号里那份真名会照原样漏给客户。
    只在"本型号确实要洗厂商"时调用（见 :func:`_mask_vendor_of_reported`）。

    命中不到厂商名（型号本就不含它）时原样返回，不误伤型号里含相同字母的其它片段：
    用 ``\b`` 整词边界，只削掉作为独立词出现的厂商名，再收敛多余空白。
    """
    model = str(model or "").strip()
    vendor = str(vendor or "").strip()
    if not model or not vendor:
        return model
    pattern = re.compile(rf"\b{re.escape(vendor)}\b", re.IGNORECASE)
    return re.sub(r"\s+", " ", pattern.sub(" ", model)).strip()


def _mask_vendor_of_reported(row: dict, catalog: ProductCatalog | None) -> str | None:
    """未收窄命中时，按**全表 PCI** 判断该产品是否要洗厂商名；要则返回洗后的展示名，否则 ``None``。

    为什么需要它：未选产品时 ``only=()`` 在选中范围里命中不到任何行（``selected(())`` 为空），
    于是 ``matched_label`` 不会被设 → 设备表回落硬件自报的厂商，敏感真名就泄到客户界面。

    型号**沿用设备自报值**：没点名产品时产品表对型号不权威（同芯片不同型号），但厂商名
    一旦某型号配了 ``display_vendor`` 就必须对客户洗掉 —— 所以只洗厂商、不改型号。

    洗厂商时**顺带从型号串里剔掉真名**：设备可能把厂商烙进 model（``"Sugon 400GS1-1380-A"``），
    只换厂商字段会漏 —— 见 :func:`_strip_vendor_from_model`。
    """
    if catalog is None:
        return None
    product = matched_product_of_row(row, catalog)  # only=None → 全表 PCI 命中
    if product is None or product.display_vendor is None:
        return None  # 没命中，或该产品没配 display_vendor → 不洗（沿用设备自报）
    model = _strip_vendor_from_model(row.get("model"), product.vendor)
    return display_label(product.vendor_display, model)


# ---------------------------------------------------------------------- # #
# 自由文本脱敏：把日志 / 控制台里的真实厂商名按配置表 display_vendor 洗掉
# ---------------------------------------------------------------------- # #

#: 脱敏规则：``(编译好的厂商名正则, {小写真实厂商名: 展示名})``；``None`` = 不洗（透传）。
VendorLogMask = tuple[re.Pattern[str], dict[str, str]] | None


def compile_vendor_log_mask(mapping: dict[str, str] | None) -> VendorLogMask:
    """由 ``{小写真实厂商名: 展示名}`` 映射编译脱敏规则；空映射 → ``None``（透传）。

    这是 :func:`build_vendor_log_mask` 的**内核**，也供直接拿全局脱敏表
    （:mod:`firmware_manager.vendor_mask`）编译时复用。匹配**不区分大小写**、
    厂商名互为前缀时**长名在前**（正则选择支取最先命中，短名先中会把长名洗残）。
    """
    replacements: dict[str, str] = {}
    for vendor, display in (mapping or {}).items():
        name = str(vendor or "").strip().lower()
        if not name:
            continue
        replacements[name] = "" if display is None else str(display)
    if not replacements:
        return None
    names = sorted(replacements, key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(name) for name in names), re.IGNORECASE)
    return pattern, replacements


def build_vendor_log_mask(
    products: Iterable[ProductModel], *, extra: dict[str, str] | None = None
) -> VendorLogMask:
    """由产品型号配置表 + 全局脱敏表构造自由文本脱敏规则（同一套 ``display_vendor`` 三态）。

    两个来源**合并生效，取最保守口径**：

    * ``products`` 里**写了** ``display_vendor`` 的行：中性名→替换、留空→去名；
    * ``extra``（来自 :mod:`firmware_manager.vendor_mask` 的全局表）按**厂商**声明，
      独立于型号是否存活 —— 这正是补上「注释掉的产品扫描时露真名」那块缺口的来源。
    * 两边都没涉及的厂商 → 不洗；一处都没给（``products`` 无 display_vendor 且 ``extra``
      空）→ 返回 ``None``，文本原样透传（既有行为零变化）。

    **同厂商冲突时以隐藏为准**：任一处把该厂商留空（``""``）即用留空 —— 与「同厂商多行
    取最保守」的既定口径一致；都给了中性名时保留先登记的值（全局表为底，型号表可覆盖，
    但不会把「隐藏」放宽成「中性名」）。

    **为什么洗文本而不是洗个别字段**：真实厂商名会经 Adapter 类名
    （``SugonIBAdapter: 厂商工具 shcacli 不可用``）、固件路径（``ib/Sugon/…``）与厂商
    工具原始输出混进日志 / CLI 控制台 —— 来源分散在引擎、Worker 与工具回显里，只有在
    出口统一洗才不会再随新增打印点漏出去。匹配**不区分大小写**：表里可能写 ``broadcom``，
    而类名是 ``BroadcomRAIDAdapter``。

    GUI 与 CLI 共用本函数（口径只写一份）：界面由 :mod:`gui.presentation` 再导出，
    CLI ``scan`` 直接调用。
    """
    merged: dict[str, str] = {str(k).strip().lower(): v for k, v in (extra or {}).items()}
    for product in products:
        if product.display_vendor is None:
            continue
        vendor = product.vendor.strip().lower()
        if not vendor:
            continue
        # 同厂商多处时取最保守口径：任一处留空（隐藏）即以隐藏为准。
        if vendor not in merged or product.display_vendor == "":
            merged[vendor] = product.display_vendor
    return compile_vendor_log_mask(merged)


def mask_display_label(label: str, mask: VendorLogMask) -> str:
    """把**展示用**「厂商 / 型号」标签里的真实厂商名按 ``mask`` 洗掉（``mask=None`` → 原样）。

    与 :func:`mask_vendor_names` 的区别：标签是「厂商 型号」拼接的**短串**，洗掉厂商名后
    会留下前导空格或双空格（``"sugon I400GS1"`` → ``" I400GS1"``），故这里额外收敛空白 ——
    设备表 / 计划页的「厂商 / 型号」列在**没有活型号命中**时（如产品被注释）走这条兜底，
    敏感真名不能因为「没点名型号」就泄到客户界面。型号串里烙进厂商名（``"Sugon 400GS1"``）
    同样被洗，因为匹配按整词不分大小写。
    """
    if mask is None or not label:
        return label
    pattern, replacements = mask
    scrubbed = pattern.sub(lambda hit: replacements.get(hit.group(0).lower(), ""), label)
    return re.sub(r"\s{2,}", " ", scrubbed).strip()


def mask_vendor_names(text: str, mask: VendorLogMask) -> str:
    """按脱敏规则把文本里出现过的真实厂商名换成展示名（``mask=None`` → 原样）。

    日志打印是**热路径**（执行期上万行）：没配脱敏时立即返回，
    配了也只是单次 C 级正则扫描，不引入逐行 Python 开销。
    """
    if mask is None or not text:
        return text
    pattern, replacements = mask
    return pattern.sub(lambda hit: replacements.get(hit.group(0).lower(), ""), text)


def mask_vendor_path(relative: str, mask: VendorLogMask) -> str:
    """把**固件仓库相对路径**里的真实厂商名按 `mask` 洗掉（`mask=None` → 原样）。

    与 :func:`mask_vendor_names` 的区别在**粒度**：整串洗时，厂商被留空
    （`sugon: ""`）会在路径里留下空段（`ib//I400GS1`）—— 那个空洞本身就在提示
    "这里抹掉了一个名字"，等于把脱敏的意义抵消掉。按段洗则让整段干脆消失
    （`ib/I400GS1`），与 :func:`mask_display_label` 收敛空白的意图一致
    （一个收空白、一个收空段）。

    路径段是**相对固件仓库根**的四层（`类型/厂商/型号/版本`），所以"整段消失"不会
    改变层级语义之外的任何东西；厂商名里本就不该含 `/`。
    """
    if mask is None or not relative:
        return relative
    kept: list[str] = []
    for segment in str(relative).split("/"):
        if not segment:
            continue
        shown = mask_vendor_names(segment, mask)
        if shown:
            kept.append(shown)
    return "/".join(kept)


@dataclass(frozen=True, slots=True)
class ScanNarrowing:
    """按选中产品推出的**发现层收窄参数**（交给 ``DiscoveryEngine`` / ``ScanWorker``）。

    三个字段都是"空元组 = 不收窄"的语义，与 ``DiscoveryEngine`` 的入参一致：
    不点名产品时扫描必须是全量搜索（现场常有人只想先看看这批机器上有哪些卡）。

    ``device_types`` 是 :class:`~firmware_manager.constants.DeviceType` 枚举，
    ``adapter_names`` 是 Adapter 类名 —— 后者比类型更细：HBA 类型下有两个厂商实现
    （``BroadcomHBAAdapter`` / ``Ps3HBAAdapter``），只按类型收窄挡不住另一家的工具探测。
    """

    device_types: tuple = ()
    adapter_names: tuple[str, ...] = ()
    preferred_models: tuple[str, ...] = ()

    @property
    def active(self) -> bool:
        """是否有任何一项收窄（全空 = 全量搜索）。"""
        return bool(self.device_types or self.adapter_names or self.preferred_models)


def scan_narrowing(products) -> ScanNarrowing:
    """把"选中的产品"翻译成发现层的收窄参数。

    ``preferred_models`` 只带**点名型号**：目标机上型号名读不到时（lspci 只读兜底、
    厂商工具没铺过去）发现层据此把同芯片的另一个型号挑出来 —— 它只是"偏好"，
    不影响"这台机器上有没有这类卡"的判定。
    """
    items = tuple(products or ())
    device_types = tuple(dict.fromkeys(getattr(product, "type_enum", None) for product in items))
    device_types = tuple(item for item in device_types if item is not None)
    adapter_names = tuple(
        dict.fromkeys(
            str(getattr(product, "resolved_adapter", "") or "")
            for product in items
            if getattr(product, "resolved_adapter", "")
        )
    )
    preferred_models = tuple(
        dict.fromkeys(
            str(getattr(product, "model", "") or "")
            for product in items
            if getattr(product, "model", "")
        )
    )
    return ScanNarrowing(
        device_types=device_types,
        adapter_names=adapter_names,
        preferred_models=preferred_models,
    )


def device_scope_row(device) -> dict:
    """``Device`` → **范围判定所需的最小行**（:func:`filter_rows_by_products` 的入参）。

    只带产品匹配与"是否只读发现"要用的键。GUI 传的是更全的
    ``gui.workers._device_row`` 结果（本函数字段的超集），两者对
    :func:`filter_rows_by_products` / :func:`tool_priming_needed` 完全等价 ——
    所以 CLI 不必为了用同一份过滤而去复刻一份界面行。
    """
    metadata = getattr(device, "metadata", None) or {}
    return {
        "host_id": getattr(device, "host_id", "") or "",
        "device_id": getattr(device, "device_id", "") or "",
        "pci_address": getattr(device, "pci_address", "") or "",
        "device_type": getattr(getattr(device, "device_type", None), "value", "") or "",
        "vendor": getattr(device, "vendor", "") or "",
        "model": getattr(device, "model", "") or "",
        "firmware_version": getattr(device, "firmware_version", "") or "",
        "pci_vendor_id": getattr(device, "pci_vendor_id", "") or "",
        "pci_device_id": getattr(device, "pci_device_id", "") or "",
        "subsystem_vendor_id": getattr(device, "subsystem_vendor_id", "") or "",
        "subsystem_device_id": getattr(device, "subsystem_device_id", "") or "",
        # ``pci_only`` = 这台设备来自 lspci 只读兜底（厂商工具没认出它）。
        # 「补铺工具」的判据要用它，见 :func:`tool_priming_needed`。
        "pci_only": str(metadata.get("source", "")).lower() == "lspci",
    }


def product_of_row(
    row: dict,
    catalog: ProductCatalog | None,
    *,
    only: tuple[str, ...] | None = None,
) -> ProductModel | None:
    """设备行 → 命中的产品（只在 ``only`` 收窄范围内找）。

    ``row`` 是"扫描结果行"（``gui.workers._device_row`` / CLI 的等价结构），
    只读 ``vendor`` / ``model`` / PCI 四件套这几个键。子系统 ID 是"同
    ``vendor:device`` 的两个型号"（9560-16i / 9560-8i）唯一的区分依据 ——
    配置表里写了子系统，这里就必须把设备侧的值传下去，否则判定会退化成
    "按表内顺序取第一条"。

    ``enabled: false`` 的行永远命中不到（候选池只收启用的行，见
    :meth:`ProductCatalog._pool`）：它与"根本没登记"的行在这里同等对待。
    以前这里开过一个 ``include_disabled`` 的口子，只为设备页那一句"它是停用的
    不是没登记"；那句措辞已按用户 2026-10-15 口径取消，口子跟着拆了。
    """
    if catalog is None:
        return None
    return catalog.find_device_product(
        vendor=row.get("vendor"),
        model=row.get("model"),
        only=only,
        pci_vendor_id=row.get("pci_vendor_id"),
        pci_device_id=row.get("pci_device_id"),
        subsystem_vendor_id=row.get("subsystem_vendor_id"),
        subsystem_device_id=row.get("subsystem_device_id"),
    )


def matched_product_of_row(
    row: dict, catalog: ProductCatalog | None, *, only: tuple[str, ...] | None = None
) -> ProductModel | None:
    """设备行 → **PCI 身份确实对上**的产品（``pci_match_level > 0``），否则 ``None``。

    "命中"与"身份对上"是两回事：型号字符串命中可能只是同芯片的另一个型号
    （引擎在 lspci 只读兜底时只能按 ``vendor:device`` 猜）。只有 PCI 身份对上，
    产品表的名字才是权威 —— 本函数是这条判据的**唯一实现**，
    :func:`product_label_of_row` 与 :func:`filter_rows_by_products` 都走它。
    """
    product = product_of_row(row, catalog, only=only)
    if product is None:
        return None
    level = product.pci_match_level(
        pci_vendor_id=row.get("pci_vendor_id"),
        pci_device_id=row.get("pci_device_id"),
        subsystem_vendor_id=row.get("subsystem_vendor_id"),
        subsystem_device_id=row.get("subsystem_device_id"),
    )
    return product if level > 0 else None


def product_label_of_row(
    row: dict,
    catalog: ProductCatalog | None,
    *,
    only: tuple[str, ...] | None = None,
    vendor_mask: VendorLogMask = None,
) -> str:
    """设备行 → 「厂商 / 型号」展示名（界面设备页与 CLI ``scan`` **共用同一份口径**）。

    界面上这一列是 ``matched_label or 设备自报的厂商 / 型号``；本函数把那句话
    固化成一份实现，供没有"行富化"这一步的调用方（CLI 文本表）直接用，
    免得两处各写一遍"什么时候该用产品表的名字"。

    PCI 身份对上时用产品表口径的型号（权威，见 :func:`matched_product_of_row`）；
    否则用设备自报的厂商 / 型号 —— 读不到就返回空串，调用方自己决定占位符。

    ``vendor_mask``（含全局厂商脱敏表）是**没有活型号命中时的兜底**：产品被注释 / 未点名时，
    命中不到带 ``display_vendor`` 的 product，``_mask_vendor_of_reported`` 也拦不住，
    此时按全局表把厂商名从标签里洗掉（见 :func:`mask_display_label`）。
    """
    product = matched_product_of_row(row, catalog, only=only)
    if product is not None:
        return product_aware_label(
            product, row_vendor=row.get("vendor"), row_model=row.get("model")
        )
    # 收窄范围里没命中（含"未选产品"）→ 仍按全表 PCI 判断是否要洗厂商；型号沿用设备自报。
    masked = _mask_vendor_of_reported(row, catalog)
    if masked is not None:
        return masked
    # 连全表 PCI 都没命中（产品被注释 / 不在表里）→ 按全局脱敏表兜底洗厂商，防真名泄出。
    return mask_display_label(display_label(row.get("vendor"), row.get("model")), vendor_mask)


def filter_rows_by_products(
    rows: list[dict],
    catalog: ProductCatalog | None,
    *,
    only: tuple[str, ...] | None = None,
    vendor_mask: VendorLogMask = None,
) -> list[dict]:
    """只保留属于**选中产品型号**的设备行；**一个型号都没选 = 全部保留**。

    空选择返回全部（而不是空表）：现场常有人只想先看看"这批机器上到底有哪些卡"，
    扫描照跑、表里照列，只是生成计划时仍须点名产品（计划必须有目标版本）。

    命中结果带上 ``product_key`` / ``product_label``，供界面显示与分组；
    当设备的 PCI 身份确实对上该产品时（``pci_match_level > 0``）另带
    ``matched_label`` —— 引擎在 lspci 只读兜底时只能按 ``vendor:device`` 猜型号，
    猜出来的可能是同芯片的另一个型号（现场：2230-18i 被写成 2230-16i），
    此时产品表才是权威。**不强改 ``row["model"]``**：那是设备自报的原始值，
    还要留给排障与"设备上报了什么"的对照。
    """
    keys = tuple(only or ())
    scoped = bool(keys)
    kept: list[dict] = []
    for row in rows:
        product = product_of_row(row, catalog, only=keys)
        if scoped and product is None:
            continue
        enriched = dict(row)
        if product is not None:
            enriched["product_key"] = product.key
            enriched["product_label"] = product.label
            # **不再调一次 matched_product_of_row**：那个函数内部就是"再查一遍
            # product_of_row + 判 pci_match_level"，而 product 已经是同一次查询的结果。
            # 128 台设备 × 每次勾选都白扫一遍全表候选池，实测占一次重画的 ~10%
            # （2026-10-29）。判据完全等价（同一 catalog、同一 only、同一行）。
            if (
                product.pci_match_level(
                    pci_vendor_id=row.get("pci_vendor_id"),
                    pci_device_id=row.get("pci_device_id"),
                    subsystem_vendor_id=row.get("subsystem_vendor_id"),
                    subsystem_device_id=row.get("subsystem_device_id"),
                )
                > 0
            ):
                # 命中产品且配了 display_vendor 时，扫描设备表的「厂商 / 型号」也要洗厂商，
                # 否则客户界面会从硬件自报厂商里漏出敏感名（与产品页 label 同一口径）。
                enriched["matched_label"] = product_aware_label(
                    product, row_vendor=row.get("vendor"), row_model=product.model
                )
        elif (masked := _mask_vendor_of_reported(row, catalog)) is not None:
            # **未选产品**（only=() 在选中范围里命中不到）时也要洗厂商：按全表 PCI 判断，
            # 型号沿用设备自报。敏感真名不能因为"没点名型号"就泄到客户界面。
            # 注意不设 product_key："空选中不归属"是既定语义（见相关测试）。
            enriched["matched_label"] = masked
        elif vendor_mask is not None:
            # 连全表 PCI 都没命中（产品被注释 / 不在表里）→ 按全局脱敏表兜底洗厂商名，
            # 只在确实洗出了差异时才设 matched_label（否则维持"回落设备自报"的既有语义）。
            reported = display_label(row.get("vendor"), row.get("model"))
            scrubbed = mask_display_label(reported, vendor_mask)
            if scrubbed != reported:
                enriched["matched_label"] = scrubbed
        kept.append(enriched)
    return kept


def split_unregistered_rows(
    rows: list[dict],
    catalog: ProductCatalog | None,
) -> tuple[list[dict], list[dict]]:
    """按**是否在配置表在册且启用**把设备行分成 ``(在册, 未在册)`` 两堆（设备页默认只画前者）。

    "未在册" = 这张卡在 ``products.yaml`` 里**拿不到一个启用的产品行**：被 ``#`` 注释掉、
    被删掉、从未登记，或者写了 ``enabled: false``（长期停用）。这几类在设备页里**同一个
    后果**：扫描照样扫得到（发现层由硬件与 Adapter 决定，``ibstat`` / ``storcli64`` /
    ``lspci`` class 一个字都不读配置表），但永远匹配不到固件，在设备表里就是一行
    "看着可升、目标版本却永远是 —"的噪音。把它们默认藏起来，设备页就只剩"这张表管得着的卡"。

    藏起来时**不区分是哪一类**（用户 2026-10-15 口径：停用的产品不得在任何地方出现，
    连解释它的那句措辞也不行）：以前这里靠 :func:`classify_hidden_rows` 回头再拆一次
    以区分"停用"与"未登记"，那个口子已连实现一起拆掉。

    判据**刻意取宽松的那一个**：走 :func:`product_of_row` 且**不传 ``only``** ——
    PCI ID 优先、型号字符串两轮兜底，问的是"表里有没有这条启用的产品"，与"用户这次点了
    哪几款"无关。收紧判据（比如要求 PCI 身份也对上）会让型号串略有出入的**在册**卡
    被误藏 —— 少看一张能刷的卡，比多看一行噪音严重得多。

    配置表读不到（``catalog is None``）时**全部算在册**：表坏了不是设备的错，
    这时宁可照旧列出全部，也不能让设备页凭空变空。
    """
    if catalog is None:
        return list(rows), []
    registered: list[dict] = []
    unregistered: list[dict] = []
    for row in rows:
        bucket = registered if product_of_row(row, catalog) is not None else unregistered
        bucket.append(row)
    return registered, unregistered


def version_plan_of(products, selected_versions: dict[str, str]) -> tuple[tuple, ...]:
    """``((产品, 版本), …)``：本次要刷的"产品 + 版本"组合（未选版本的不含在内）。

    "选中的产品"与"各产品点名的目标版本"是两个独立状态（界面上下拉 + 表格），
    组合成一份计划口径后，扫描 / 计划 / 传送 / 预检四处都从它派生 ——
    少一处现算就会出现"计划按 2.10.0.6、传送却铺了另一个版本"。
    """
    result = []
    for product in products or ():
        version = str((selected_versions or {}).get(product.key) or "")
        if version:
            result.append((product, version))
    return tuple(result)


def _resolve_key(path: Path) -> str | None:
    """解析后的路径键；解析不了返回 ``None``（调用方按"不匹配"处理，不猜）。

    抽出来的唯一理由是**性能**：``Path.resolve()`` 在 Windows 上要走一次
    ``nt._getfinalpathname``（本机实测 0.43 ms / 次）。:func:`manifest_of_product`
    原来对清单里**每一条**都调一次，于是"选一个型号"的代价随仓库体积线性上涨。
    这里不缓存 —— 缓存会让"网盘临时掉线 / 目录被替换"永久记成坏路径；
    把解析次数降到每次调用一次就已经拿回了绝大部分收益。
    """
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except OSError:  # pragma: no cover - 极端路径问题
        return None


def index_by_source(manifests) -> dict[str, object]:
    """``{解析后的 source_path: manifest}``；同一路径重复出现时**保留先出现的那份**。

    与 :func:`manifest_of_product` 原来的「顺序遍历、首个命中即返回」同义 ——
    只是把「每条都 ``resolve()``」从「每个查询各来一遍」降到「每份清单只来一遍」。
    """
    index: dict[str, object] = {}
    for manifest in manifests or ():
        source = getattr(manifest, "source_path", None)
        if not source:
            continue
        key = _resolve_key(Path(source))
        if key is None:
            continue
        index.setdefault(key, manifest)
    return index


def manifest_of_product(
    repo, root, product, version: str, *, manifests=None, index=None, component=None
):
    """定位"某产品 + 某版本"的 Manifest（按 ``source_path`` **精确比对**）。

    不用 Matcher 反查是刻意的：Matcher 是**按硬件身份**匹配的，而这里要的是
    "用户点名的那一版" —— 两者可能不是同一个（例如仓库里同型号有两版）。
    按路径精确取，才不会出现"界面/命令行选 2.10.0.6、实际刷了另一个版本"。

    ``manifests`` 可传入**已加载的**清单，避免调用方（GUI 在"索引损坏 → 弹框修复
    → 重试"那条路径上）把整仓读两遍。读不到仓库 / 找不到该路径都返回 ``None``
    （**不猜**）。

    ``index`` 可传入 :func:`_index_by_source` 的结果：一次界面刷新里要为 N 个型号
    各查一遍，共用同一份索引才不会把同一批 ``source_path`` 反复 ``resolve()``。
    传了 ``index`` 就不再需要 ``manifests``（两者都传时以 ``index`` 为准）。

    ``component``（组件化升级，2026-10-15）：只接**声明了该组件**的那份 manifest。
    路径命中的 manifest 组件不符时返回 ``None`` —— 不"换一份凑合"，也不静默按固件刷，
    否则"选了 CPLD 却刷了固件"就是本仓最不可接受的静默失败。
    """
    if root is None or product is None or not version:
        return None
    target = Path(root) / product.firmware_dir / version / MANIFEST_FILE_NAME
    # ``resolve()`` 是本函数唯一碰盘的地方（Windows 上一次 ``nt._getfinalpathname``
    # 实测约 0.43 ms）。原先对清单里**每一条**都调一次，于是"选一个型号"的代价
    # 随仓库体积线性上涨 —— 勾满 24 个型号实测卡 2.6 s（2026-10-29）。现在同一批
    # ``source_path`` 只解析一遍（见 :func:`_index_by_source`），比对口径不变。
    target_key = _resolve_key(target)
    if target_key is None:
        return None
    if index is None:
        if manifests is not None:
            index = index_by_source(manifests)
        elif repo is None:
            return None
        else:
            # 仓库自带 ``source_index()`` 时直接用它：索引跟着清单戳缓存，
            # 一次刷新里 N 个型号共用同一份，不必各扫一遍整仓。
            getter = getattr(repo, "source_index", None)
            try:
                index = getter() if callable(getter) else index_by_source(repo.load_all())
            except Exception:
                return None
    manifest = index.get(target_key)
    if manifest is None:
        return None
    if component is not None and getattr(manifest, "component", None) != component:
        # 路径对上了，但那份包声明的是另一个组件 —— 当作"没有该组件的包"。
        return None
    return manifest


def scan_failure_is_unreachable(item: dict) -> bool:
    """一条扫描失败明细是否属于"压根没连上"（SSH 连接 / 认证失败）。"""
    return str(item.get("error_code") or "") in CONNECT_ERROR_CODES


def unreachable_host_ids(scan_failures) -> set[str]:
    """最近一次扫描里"压根没连上"的主机 ID 集合。

    **为什么计划与传送都要按它剔主机**：主机不可达时，库内留着的是**上次成功扫描**
    的旧设备台账（``upsert_devices`` 只在扫到设备时写入、从不删除既有行）。这台机器
    现在连不上，本就无法刷写（执行期预检会以 ``SSH_CONNECT_FAILED`` 硬阻断），
    把旧卡留在计划里只会让「设备」页显示一张"看着可升、其实连不上"的行。

    **只收"不可达"**，不含"可达但没认出设备 / 类型不匹配" —— 后两者库内设备反映的是
    当前真实状态，不该被剔除。没有扫描结果时返回空集：不剔除任何主机，
    离线规划路径与"未扫描就生成计划"的行为都不受影响。
    """
    ids: set[str] = set()
    for item in scan_failures or ():
        host_id = str(item.get("host_id") or "")
        if host_id and scan_failure_is_unreachable(item):
            ids.add(host_id)
    return ids


def tool_priming_needed(
    *,
    scan_rows,
    products,
    catalog: ProductCatalog | None,
    only: tuple[str, ...] | None = None,
    adapter_failures=(),
) -> bool:
    """本次扫描是否"因目标机缺厂商 CLI 而只能只读发现"，值得先铺一次工具再重扫。

    三条判据，缺一不可（宁可少做一次无用传送，也不要在每次扫描后都白铺一遍）：

    * 扫描结果里有**属于所选产品**的只读设备（``pci_only``）—— 这些设备
      ``adapter=PciFallback``，永远进不了刷写；
    * 所选产品里至少有一个**能解析出 Adapter 实现** —— 没有实现时（产品表里那些
      还没写解析器的 PCIe Switch）铺了工具也认不出来；
    * 本次扫描的 Adapter 失败里确实有 ``TOOL_MISSING`` —— 而不是"命令跑得起来、
      输出解析不了"这类铺工具解决不了的问题。
    """
    readonly = [row for row in (scan_rows or ()) if row.get("pci_only")]
    if not readonly:
        return False
    if not any(getattr(product, "resolved_adapter", "") for product in products or ()):
        return False
    # 只读行也得**属于所选产品**：选 2230-18i 而机上只有 Intel 网卡时，
    # 把 ps3cli 铺过去也认不出网卡（那是另一个厂商的 Adapter）。
    if not filter_rows_by_products(readonly, catalog, only=only):
        return False
    codes = {
        str(code)
        for item in (adapter_failures or ())
        for code in (item.get("adapter_error_codes") or ())
    }
    return ErrorCode.TOOL_MISSING.value in codes
