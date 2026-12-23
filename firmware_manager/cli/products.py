"""CLI 侧的「产品型号 + 目标版本 + 是否重启」装配（与 GUI 第 2 步**同一份口径**）。

GUI 的第 2 步是一张"产品型号下拉 + 逐行目标版本 + 逐行机器是否重启"的表格；
CLI 没有表格，用三组选项表达同一件事：

============================ ==========================================
选项                          对应界面上的什么
============================ ==========================================
``--product KEY``            在「产品型号」下拉里勾选这个型号（可多次）
``--product-version KEY=VER`` 表格里这一行的「目标版本」
``--reboot-for KEY=yes|no``   表格里这一行的「机器是否重启」
============================ ==========================================

解析出来的东西全部交给 Core（``product_scope`` / ``distribution_plan`` /
``planner.build_selected_entry``）—— 与 GUI 走同一份实现，
这就是"CLI 与 GUI 对齐"的落点：命令体只做参数解析，口径只有一份。

**为什么不给产品型号就不许生成计划**：与界面一致 —— 计划里必须写明"刷成哪一版"。
扫描不受此限（不指定 = 全量搜索）。
"""

from __future__ import annotations

from pathlib import Path

import click

from ..catalog import ProductCatalog, ProductModel, catalog_path_for, load_catalog, versions_of

__all__ = [
    "catalog_of",
    "global_vendor_map_of",
    "parse_bool_pairs",
    "parse_pairs",
    "product_option",
    "product_version_option",
    "reboot_choices",
    "reboot_for_option",
    "resolve_products",
    "resolve_version_plan",
]

# ---------------- 选项装饰器 ----------------
product_option = click.option(
    "--product",
    "product_keys",
    multiple=True,
    metavar="KEY",
    help="按产品型号收窄（对齐界面「选择产品型号」）；可多次。KEY 取自 config/products.yaml",
)
product_version_option = click.option(
    "--product-version",
    "product_versions",
    multiple=True,
    metavar="KEY=VERSION",
    help="为某个产品点名目标版本（对齐界面第 2 步的「目标版本」列）；可多次。"
    "不指定时取该产品在仓库里的最新版",
)
reboot_for_option = click.option(
    "--reboot-for",
    "reboot_for",
    multiple=True,
    metavar="KEY=yes|no",
    help="为某个产品选择「机器是否重启」（对齐界面第 2 步的该列）；可多次。"
    "未指定的产品按 --reboot/--no-reboot 的全局值处理",
)


# ---------------- 解析 ----------------
def _split_pairs(items: tuple[str, ...], *, flag: str) -> list[tuple[str, str]]:
    """``KEY=VAL`` 逐项拆开；形状不对直接报参数错误（不猜）。"""
    pairs: list[tuple[str, str]] = []
    for raw in items:
        key, separator, value = str(raw).partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not key or not value:
            raise click.UsageError(f"{flag} 需形如 KEY=VALUE，实得 {raw!r}")
        pairs.append((key, value))
    return pairs


def parse_pairs(items: tuple[str, ...], *, flag: str) -> dict[str, str]:
    """``KEY=VALUE``（可多次）→ 字典；同一个 KEY 重复出现时报错。

    重复给同一个 KEY 一定是笔误（后一个静默覆盖前一个，用户还以为两行都生效了）。
    """
    result: dict[str, str] = {}
    for key, value in _split_pairs(items, flag=flag):
        if key in result:
            raise click.UsageError(f"{flag} 里 {key} 出现了多次")
        result[key] = value
    return result


#: ``yes`` / ``no`` 的中文与常见写法（大小写不敏感）。
_TRUE_WORDS = frozenset({"yes", "y", "true", "1", "是"})
_FALSE_WORDS = frozenset({"no", "n", "false", "0", "否"})


def parse_bool_pairs(items: tuple[str, ...], *, flag: str) -> dict[str, bool]:
    """``KEY=yes|no``（可多次）→ 字典。取值只认"是/否"这两类写法，其余报错。"""
    result: dict[str, bool] = {}
    for key, value in _split_pairs(items, flag=flag):
        word = value.lower()
        if word in _TRUE_WORDS:
            result[key] = True
        elif word in _FALSE_WORDS:
            result[key] = False
        else:
            raise click.UsageError(f"{flag} 的取值只能是 yes/no，实得 {key}={value}")
    return result


# ---------------- 产品表 ----------------
def catalog_of(ctx) -> ProductCatalog:
    """读主控侧的产品型号配置表（``<settings 目录>/products.yaml``）。

    路径由 ``settings.yaml`` 的位置推出（与 GUI 完全一致）—— CLI 可能在任意 cwd
    被调用，按 cwd 找会读到另一份表，而"界面里选得到、命令行选不到"最难排查。
    """
    path = catalog_path_for(Path(ctx.settings_path))
    return load_catalog(path)


def global_vendor_map_of(ctx) -> dict[str, str]:
    """读全局厂商脱敏表为 ``{小写厂商名: 展示名}``（与 GUI :meth:`_load_global_vendor_map` 同一口径）。

    路径跟着 ``settings.yaml`` 走（与 :func:`catalog_of` 同——CLI 可能在任意 cwd 被调用）。
    这张按厂商声明、独立于 products.yaml 存活的全局表，才能兜住「产品被注释后硬件发现
    仍回填真名」那块缺口（见 :mod:`firmware_manager.vendor_mask`）。读不到 / 读坏返回
    空并提醒一句 —— 脱敏是增强，不得拦住扫描 / 传送主流程。
    """
    from ..vendor_mask import load_vendor_mask, vendor_mask_path_for

    try:
        table = load_vendor_mask(vendor_mask_path_for(Path(ctx.settings_path)))
    except Exception as exc:
        click.echo(f"  ⚠ 全局厂商脱敏表读取失败（本次仅按产品表洗）：{exc}", err=True)
        return {}
    for problem in table.problems:
        click.echo(f"  ⚠ 全局厂商脱敏表：{problem}", err=True)
    return dict(table.vendors)


def resolve_products(
    catalog: ProductCatalog, keys: tuple[str, ...], *, flag: str = "--product"
) -> tuple[ProductModel, ...]:
    """按选择集取产品（**保持表内顺序**，与界面下拉一致）。

    只认**启用**的行：界面下拉里没得选的东西，命令行也不该能选 —— 两边口径不一致
    就会出现"GUI 刷不到、CLI 却刷了"这种无从解释的偏差。

    未知键直接报错并列出表内可用项 —— 静默忽略会让运维以为"按 A 型号规划了"，
    实际按的是全量（批量操作里的静默是危险的，与 ``--hosts`` 同一立场）。

    **表里被停用的行与从未登记的键共用一句「不受支持」**（用户 2026-10-15 口径：
    停用的产品不得在任何地方出现，包括"那一行在表里却写 enabled: false"这种
    解释）—— 区分本身就是把停用名单反推出来。下一步动作也不在这里说：字段怎么用
    只写在 config/products.yaml 的表头注释与用户手册里。
    """
    if not keys:
        return ()
    wanted = {str(key).strip() for key in keys if str(key).strip()}
    products = tuple(item for item in catalog.enabled_products if item.key in wanted)
    found = {item.key for item in products}
    unknown = sorted(wanted - found)
    if unknown:
        known = "、".join(sorted(item.key for item in catalog.enabled_products)) or "(配置表为空)"
        raise click.UsageError(
            f"{flag} 指定的产品不受支持：{'、'.join(unknown)}\n"
            f"  表内可用：{known}\n"
            f"  要新增支持：在 {catalog.source} 的 products: 下补一行"
            "（model / vendor / device_type / firmware_dir 必填），改完保存即生效"
        )
    return products


def resolve_version_plan(
    products: tuple[ProductModel, ...],
    versions: dict[str, str],
    *,
    root: Path | None,
    flag: str = "--product-version",
) -> tuple[tuple[ProductModel, str], ...]:
    """``((产品, 目标版本), …)`` —— 与界面第 2 步的表格逐行对应。

    没显式点名版本的产品，取它在仓库里的**最新版**（``versions_of`` 已按版本语义倒序，
    界面也是这么自动选的）。一个版本都取不到的产品直接报错：那种情况下"生成计划"
    只会得到一堆 ``NO_MATCH``，不如当场说清该先去上传固件。
    """
    unknown = sorted(set(versions) - {item.key for item in products})
    if unknown:
        raise click.UsageError(
            f"{flag} 里的产品没有被 --product 选中：{'、'.join(unknown)}"
            "（先选中该型号，再为它点名版本）"
        )

    plan: list[tuple[ProductModel, str]] = []
    missing: list[str] = []
    for product in products:
        version = str(versions.get(product.key) or "").strip()
        if not version:
            available = versions_of(root, product) if root is not None else ()
            version = available[0] if available else ""
        if not version:
            missing.append(product.label)
            continue
        plan.append((product, version))
    if missing:
        raise click.UsageError(
            "以下产品在固件仓库里还没有可用版本（先上传固件，或用 "
            f"{flag} 点名一个已有版本）：{'、'.join(missing)}"
        )
    return tuple(plan)


def reboot_choices(
    products: tuple[ProductModel, ...], pairs: dict[str, bool], *, default: bool
) -> dict[str, bool]:
    """逐产品的「机器是否重启」。

    界面把这一列做成**必选**（没选就拦下）；CLI 用 ``--reboot-for`` 逐产品给，
    没给的产品回落到全局的 ``--reboot/--no-reboot``。回落方向是**保守的**：
    默认值是 ``--no-reboot``（不重启），与"升级后重启需显式要求"一致。
    """
    unknown = sorted(set(pairs) - {item.key for item in products})
    if unknown:
        raise click.UsageError(f"--reboot-for 里的产品没有被 --product 选中：{'、'.join(unknown)}")
    return {product.key: bool(pairs.get(product.key, default)) for product in products}
