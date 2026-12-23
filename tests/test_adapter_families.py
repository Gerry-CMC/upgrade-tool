"""``(tool, device_type) → Adapter`` 的解析规则（用户要求 2 的回归钉子）。

用户口径：**只维护 ``config/products.yaml`` 一份文件**。所以本文件钉两件事：

1. 表里每一条**都**能解析出一个已注册的 Adapter —— 解析不出来的型号会在
   扫描阶段静默变成"没有可用 Adapter"（旧实现就直接掉进 ``UNSUPPORTED``）；
2. 往**已有工具家族**加型号时**不需要改任何代码清单** ——
   这正是"单一维护点"的含义。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.adapters.families import FAMILIES, resolve_adapter_name
from firmware_manager.adapters.registry import ADAPTER_REGISTRY, ensure_adapters_loaded
from firmware_manager.catalog import ProductModel, load_catalog

pytestmark = pytest.mark.failure_scenario


def test_every_family_target_is_registered() -> None:
    """``FAMILIES`` 指向的每个类名都必须真的注册过。

    写错一个类名（改名后忘改这里）的症状是"某个型号扫得到、却永远刷不了"，
    且只在真机上暴露 —— 这条把整张表钉住。
    """
    ensure_adapters_loaded()
    missing = sorted({name for name in FAMILIES.values() if name not in ADAPTER_REGISTRY})

    assert not missing, f"FAMILIES 指向了未注册的 Adapter：{missing}"


def test_shipped_catalog_resolves_every_row() -> None:
    """随包发布的 ``products.yaml`` **每一行**都要解析出 Adapter。

    这是用户要求"products.yaml 里列出的型号均需支持发现、刷写"的直接断言：
    少一个解析结果，那个型号在现场就是刷不动的。
    """
    ensure_adapters_loaded()
    catalog = load_catalog(Path(__file__).resolve().parents[1] / "config" / "products.yaml")

    assert catalog.problems == (), f"产品表本身有问题：{catalog.problems}"
    unresolved = [f"{item.vendor} {item.model}" for item in catalog if not item.resolved_adapter]

    assert not unresolved, (
        f"以下型号在 products.yaml 里登记了，却解析不出 Adapter（现场将无法刷写）：{unresolved}\n"
        "若它们用的是全新工具，需要在 adapters/families.py 与对应厂商模块里补解析器。"
    )


def test_adding_a_model_to_an_existing_family_needs_no_code_change() -> None:
    """**已有工具家族的型号，加一行就够** —— 不必改 registry / families / 任何清单。

    造一个表里还没有的型号（同一 ``(ps3cli, raid)`` 家族），确认它自动解析到
    与既有型号相同的实现。这条断言存在的意义是把"单一维护点"从口号变成回归：
    哪天有人把适配改成"必须逐个登记型号"，这里会先红。
    """
    existing = ProductModel(
        model="3260-10i",
        vendor="Linkdata",
        device_type="raid",
        firmware_dir="raid/Linkdata/3260-10i",
        tool="ps3cli",
    )
    brand_new = ProductModel(
        model="3999-99i",  # 表里没有的型号
        vendor="Linkdata",
        device_type="raid",
        firmware_dir="raid/Linkdata/3999-99i",
        tool="ps3cli",
    )

    assert brand_new.resolved_adapter == existing.resolved_adapter
    assert brand_new.resolved_adapter == "LinkdataRAIDAdapter"


def test_unknown_tool_resolves_to_nothing_not_an_exception() -> None:
    """没实现过的工具 → ``None``（调用方据此给"暂不支持"），而不是抛异常。

    抛异常会把整次扫描带走：一台机器上有一种没实现的卡，其余卡也跟着扫不出来。
    """
    assert resolve_adapter_name("never-heard-of-it", "raid") is None
    assert resolve_adapter_name("", "raid") is None
    assert resolve_adapter_name("ps3cli", "") is None
