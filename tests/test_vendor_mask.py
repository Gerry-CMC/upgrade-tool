"""全局厂商脱敏表（``config/vendor_mask.yaml`` + ``firmware_manager/vendor_mask.py``）验收。

**要治的现场症状**（2026-10-14）：在 products.yaml 里把 Sugon IB 型号行注释掉后，
扫描设备表却出现 ``sugon I400GS1-1380-A`` 真名 —— 因为设备发现是**硬件驱动**的
（ibstat / lspci class），身份回填来自固件仓库 manifest（vendor: sugon），都不看
products.yaml；而 ``display_vendor`` 挂在型号行上，注释即失效。

这组用例把「厂商脱敏从 products.yaml 解耦成独立全局表」的口径钉死：
- 加载：缺文件 / 坏结构 / 三态值 → 容错与既有行为零变化；
- 合并：全局表 + 产品表 ``build_vendor_log_mask(extra=…)`` 取最保守口径；
- 兜底洗名：``mask_display_label`` / ``product_label_of_row`` / ``filter_rows_by_products``
  在**没有任何活型号命中**时仍按全局表洗掉真名（这正是注释产品的场景）。
"""

from __future__ import annotations

from pathlib import Path

from firmware_manager.catalog import ProductCatalog, ProductModel
from firmware_manager.product_scope import (
    build_vendor_log_mask,
    filter_rows_by_products,
    mask_display_label,
    mask_vendor_names,
    product_label_of_row,
)
from firmware_manager.vendor_mask import (
    VendorMaskTable,
    load_vendor_mask,
    vendor_mask_path_for,
)


def _product(**overrides) -> ProductModel:
    payload = {
        "model": "3260-10i",
        "vendor": "Linkdata",
        "device_type": "raid",
        "firmware_dir": "raid/Linkdata/3260-10i",
        "tool": "ps3cli",
    }
    payload.update(overrides)
    return ProductModel(**payload)


# ---------------------------------------------------------------------- # #
# 加载：文件缺失 / 三态 / 容错 / 路径定位
# ---------------------------------------------------------------------- # #


def test_missing_file_is_empty_table_not_an_error(tmp_path: Path) -> None:
    """文件不存在 = 没有全局脱敏需求（空表），与引入本表之前行为一致。"""
    table = load_vendor_mask(tmp_path / "vendor_mask.yaml")
    assert isinstance(table, VendorMaskTable)
    assert table.vendors == {}
    assert not table  # __bool__ 以「有任一脱敏条目」为准


def test_loads_tri_state_and_lowercases_vendor_keys(tmp_path: Path) -> None:
    """留空=隐藏、中性名=替换、大小写统一收小写；未登记的厂商不出现在表里。"""
    path = tmp_path / "vendor_mask.yaml"
    path.write_text(
        "version: 1\n"
        "vendors:\n"
        "  Sugon: ''\n"  # 留空 → 隐藏
        "  broadcom: 通用RAID\n",  # 中性名 → 替换
        encoding="utf-8",
    )
    table = load_vendor_mask(path)
    assert table.vendors == {"sugon": "", "broadcom": "通用RAID"}
    assert "intel" not in table.vendors  # 没登记 → 不洗


def test_bare_key_and_null_value_both_mean_hidden(tmp_path: Path) -> None:
    """``sugon:``（无值）与 ``sugon: null`` 都是「隐藏」，与 display_vendor 留空同义。"""
    path = tmp_path / "vendor_mask.yaml"
    path.write_text("vendors:\n  sugon:\n  linkdata: null\n", encoding="utf-8")
    assert load_vendor_mask(path).vendors == {"sugon": "", "linkdata": ""}


def test_comment_only_file_is_empty(tmp_path: Path) -> None:
    """纯注释 / 空文件等价于「没配」，返回空表不报错。"""
    path = tmp_path / "vendor_mask.yaml"
    path.write_text("# 只想先看看，还没决定脱敏谁\n", encoding="utf-8")
    assert load_vendor_mask(path).vendors == {}


def test_bad_top_level_structure_falls_back_to_empty_with_problem(tmp_path: Path) -> None:
    """顶层不是映射 → 整表按空处理并报 problem（宁可回退「不洗」，也不猜）。"""
    path = tmp_path / "vendor_mask.yaml"
    path.write_text("- 这不是映射\n- 是列表\n", encoding="utf-8")
    table = load_vendor_mask(path)
    assert table.vendors == {}
    assert table.problems


def test_vendor_mask_path_tracks_settings_parent() -> None:
    """路径与 catalog_path_for 同一约定：跟着 settings.yaml 的父目录走。"""
    got = vendor_mask_path_for(Path("/etc/fwm/config/settings.yaml"))
    assert got == Path("/etc/fwm/config/vendor_mask.yaml")
    assert vendor_mask_path_for(None) == Path("config/vendor_mask.yaml")


# ---------------------------------------------------------------------- # #
# 合并：build_vendor_log_mask(extra=…) 取最保守口径
# ---------------------------------------------------------------------- # #


def test_extra_mask_scrubs_vendor_even_without_any_product() -> None:
    """核心回归：产品被注释（products 为空）时，全局表仍能把真名从日志里洗掉。"""
    line = "SugonIBAdapter: 厂商工具 shcacli 不可用"
    # 只给全局表、没有任何活产品 → 仍然生成规则（旧实现这里返回 None，真名泄出）。
    mask = build_vendor_log_mask([], extra={"sugon": ""})
    assert mask is not None
    assert "Sugon" not in mask_vendor_names(line, mask)


def test_product_and_extra_conflict_takes_most_conservative() -> None:
    """同厂商两处冲突时以隐藏为准：一处留空（""）压过另一处的中性名。"""
    # 全局给了中性名，产品行留空 → 取留空（隐藏），不把"隐藏"放宽成"中性名"。
    mask = build_vendor_log_mask(
        [_product(vendor="Sugon", display_vendor="")], extra={"sugon": "通用IB"}
    )
    pattern, replacements = mask
    assert replacements["sugon"] == ""
    assert pattern.search("SugonIBAdapter")


def test_no_source_configured_returns_none() -> None:
    """一处都没配（产品无 display_vendor 且 extra 空）→ None，行为零变化。"""
    assert build_vendor_log_mask([_product()], extra=None) is None


# ---------------------------------------------------------------------- # #
# 兜底洗名：没有活型号命中时的展示出口
# ---------------------------------------------------------------------- # #


def test_mask_display_label_hides_vendor_and_collapses_space() -> None:
    """隐藏 → 只剩型号且不留前导空格；中性名 → 前缀替换。"""
    hidden = build_vendor_log_mask([], extra={"sugon": ""})
    assert mask_display_label("sugon I400GS1-1380-A", hidden) == "I400GS1-1380-A"
    # 型号串里烙进厂商名也洗（整词、不区分大小写）。
    assert mask_display_label("Sugon 400GS1-1380-A", hidden) == "400GS1-1380-A"
    renamed = build_vendor_log_mask([], extra={"sugon": "通用IB"})
    assert mask_display_label("sugon I400GS1-1380-A", renamed) == "通用IB I400GS1-1380-A"
    # mask=None 透传。
    assert mask_display_label("sugon X", None) == "sugon X"


def _ib_row() -> dict:
    """注释掉产品后、由 manifest 回填出来的设备行（真实厂商名，无活型号认领）。"""
    return {
        "host_id": "srv-06",
        "device_id": "bdf-0000:27:00.0",
        "device_type": "ib",
        "vendor": "sugon",
        "model": "I400GS1-1380-A",
        "pci_vendor_id": "1cb8",
        "pci_device_id": "11a2",
        "subsystem_vendor_id": "1cb8",
        "subsystem_device_id": "1c11",
    }


def test_product_label_of_row_falls_back_to_global_mask_for_commented_product() -> None:
    """产品不在表里（注释）→ 命中不到 product，兜底按全局表洗厂商（旧实现露真名）。"""
    empty_catalog = ProductCatalog(products=(), source=Path("config/products.yaml"))
    mask = build_vendor_log_mask([], extra={"sugon": ""})
    label = product_label_of_row(_ib_row(), empty_catalog, vendor_mask=mask)
    assert label == "I400GS1-1380-A"
    assert "sugon" not in label
    # 不传 vendor_mask（未引入全局表时的旧路径）→ 仍会露真名，钉住差异。
    assert "sugon" in product_label_of_row(_ib_row(), empty_catalog)


def test_filter_rows_sets_matched_label_only_when_global_mask_changes_it() -> None:
    """设备表：无 product 命中但全局表洗出了差异 → 设 matched_label（正文不再走自报真名）。"""
    empty_catalog = ProductCatalog(products=(), source=Path("config/products.yaml"))
    mask = build_vendor_log_mask([], extra={"sugon": ""})
    kept = filter_rows_by_products([_ib_row()], empty_catalog, vendor_mask=mask)
    assert len(kept) == 1
    assert kept[0]["matched_label"] == "I400GS1-1380-A"

    # 无全局表（mask=None）→ 不擅自设 matched_label，维持"回落设备自报"的既有语义。
    untouched = filter_rows_by_products([_ib_row()], empty_catalog)
    assert "matched_label" not in untouched[0]
