"""产品范围与传送范围装配的**共享实现**（CLI / GUI 同源）。

这两份口径此前只存在于 GUI（``gui/main.py`` 的 ``_filter_devices`` /
``_scoped_distribution`` / ``_product_tool_items`` 等）。CLI 对齐 GUI 后，
``scan`` / ``plan`` / ``distribute`` 走同一份实现 —— 本文件钉住它的行为，
也钉住"两边不能各写一份"这件事：

* **空选择 = 全量**（不点名产品时扫描必须能看全部设备）；
* **子系统冲突即让位**（同 ``vendor:device`` 的两个型号靠它分开）；
* **判不出范围时多送不漏送**（漏送要到刷写窗口才暴露）。

纯函数，不需要 Qt，也不需要真实 SSH。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from firmware_manager.catalog import ProductCatalog, ProductModel
from firmware_manager.constants import ErrorCode
from firmware_manager.core.models.host import Host
from firmware_manager.distribute import DistributionItem
from firmware_manager.distribution_plan import (
    firmware_distribution_items,
    product_tool_items,
    scoped_distribution,
)
from firmware_manager.product_scope import (
    CONNECT_ERROR_CODES,
    device_scope_row,
    display_label,
    filter_rows_by_products,
    manifest_of_product,
    product_of_row,
    scan_failure_is_unreachable,
    scan_narrowing,
    tool_priming_needed,
    unreachable_host_ids,
    version_plan_of,
)

pytestmark = pytest.mark.failure_scenario


# ---------------------------------------------------------------------- #
# 夹具：产品表 / 主机 / 工具项
# ---------------------------------------------------------------------- #
def _product(
    *,
    model: str = "9440-8i",
    vendor: str = "Broadcom",
    device_type: str = "raid",
    firmware_dir: str = "raid/Broadcom/9440-8i",
    tool: str = "storcli64",
    pci_ids: tuple[str, ...] = ("1000:10e2",),
) -> ProductModel:
    return ProductModel(
        model=model,
        vendor=vendor,
        device_type=device_type,
        firmware_dir=firmware_dir,
        tool=tool,
        pci_ids=pci_ids,
    )


def _catalog(*products: ProductModel) -> ProductCatalog:
    return ProductCatalog(products=tuple(products))


def _host(host_id: str) -> Host:
    return Host(id=host_id, address="10.0.0.1", username="root", enabled=True)


def _tool_item(tmp_path: Path, name: str) -> DistributionItem:
    path = tmp_path / name
    path.write_bytes(b"#!/bin/sh\n")
    return DistributionItem(kind="tool", local_path=path, remote_name=name, sha256="x")


# ---------------------------------------------------------------------- #
# display_label
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("vendor", "model", "expected"),
    [
        ("Linkdata", "3260-10i", "Linkdata 3260-10i"),
        ("", "3260-10i", "3260-10i"),
        ("Linkdata", "", "Linkdata"),
        ("", "", ""),
        # 型号串自带厂商前缀时不重复（设备常上报 Broadcom MegaRAID …）
        ("Broadcom", "Broadcom MegaRAID 9440-8i", "Broadcom MegaRAID 9440-8i"),
        ("broadcom", "BROADCOM X", "BROADCOM X"),
    ],
)
def test_display_label(vendor: str, model: str, expected: str) -> None:
    assert display_label(vendor, model) == expected


# ---------------------------------------------------------------------- #
# scan_narrowing
# ---------------------------------------------------------------------- #
def test_scan_narrowing_is_empty_without_products() -> None:
    narrowing = scan_narrowing(())
    assert narrowing.active is False
    assert narrowing.device_types == ()
    assert narrowing.adapter_names == ()
    assert narrowing.preferred_models == ()


def test_scan_narrowing_dedupes_and_keeps_table_order() -> None:
    products = (
        _product(model="9500-8i", device_type="hba", tool="storcli64"),
        _product(model="9500-16i", device_type="hba", tool="storcli64"),
        _product(model="3260-10i", vendor="Linkdata", device_type="raid", tool="ps3cli"),
    )
    narrowing = scan_narrowing(products)
    assert narrowing.active is True
    # 两个 hba 型号共用一个类型，不重复
    assert [item.value for item in narrowing.device_types] == ["hba", "raid"]
    assert narrowing.adapter_names == ("BroadcomHBAAdapter", "LinkdataRAIDAdapter")
    assert narrowing.preferred_models == ("9500-8i", "9500-16i", "3260-10i")


def test_scan_narrowing_skips_products_without_resolvable_adapter() -> None:
    """没写解析器的型号（如某些 PCIe Switch）不该把自己塞进 adapter_names。"""
    products = (_product(model="psw-x", device_type="switch", tool="no-such-tool"),)
    narrowing = scan_narrowing(products)
    assert narrowing.adapter_names == ()
    assert narrowing.preferred_models == ("psw-x",)


# ---------------------------------------------------------------------- #
# filter_rows_by_products / product_of_row
# ---------------------------------------------------------------------- #
def test_empty_selection_keeps_everything_and_enriches_nothing() -> None:
    catalog = _catalog(_product())
    rows = [
        {
            "vendor": "Broadcom",
            "model": "9440-8i",
            "pci_vendor_id": "1000",
            "pci_device_id": "10e2",
        },
        {"vendor": "Intel", "model": "X710", "pci_vendor_id": "8086", "pci_device_id": "1572"},
    ]
    kept = filter_rows_by_products(rows, catalog, only=())
    assert len(kept) == 2
    assert all("product_key" not in row for row in kept)


def test_selection_keeps_only_matching_rows_and_enriches_them() -> None:
    product = _product()
    catalog = _catalog(product)
    rows = [
        {
            "vendor": "Broadcom",
            "model": "9440-8i",
            "pci_vendor_id": "1000",
            "pci_device_id": "10e2",
        },
        {"vendor": "Intel", "model": "X710", "pci_vendor_id": "8086", "pci_device_id": "1572"},
    ]
    kept = filter_rows_by_products(rows, catalog, only=(product.key,))
    assert len(kept) == 1
    assert kept[0]["product_key"] == product.key
    assert kept[0]["product_label"] == product.label
    # PCI 身份确实命中 → 展示名改用产品表口径
    assert kept[0]["matched_label"] == "Broadcom 9440-8i"


def test_matched_label_hides_vendor_when_product_sets_blank_display_vendor() -> None:
    """命中产品且该产品 ``display_vendor`` 留空 → matched_label 不显示厂商。

    扫描设备表的「厂商 / 型号」列用的是 ``matched_label``：硬件自报厂商不受
    ``display_vendor`` 控制，不洗就会把敏感真名漏回客户界面。
    """
    product = ProductModel(
        model="9440-8i",
        vendor="Broadcom",
        display_vendor="",
        device_type="raid",
        firmware_dir="raid/Broadcom/9440-8i",
        tool="storcli64",
        pci_ids=("1000:10e2",),
    )
    catalog = _catalog(product)
    rows = [
        {"vendor": "Broadcom", "model": "9440-8i", "pci_vendor_id": "1000", "pci_device_id": "10e2"}
    ]

    kept = filter_rows_by_products(rows, catalog, only=(product.key,))
    assert kept[0]["matched_label"] == "9440-8i"  # 厂商被隐藏，只剩型号


def test_matched_label_uses_neutral_display_vendor_name() -> None:
    """命中产品且配了中性名 → matched_label 用中性名替掉硬件自报厂商。"""
    product = ProductModel(
        model="9440-8i",
        vendor="Broadcom",
        display_vendor="通用",
        device_type="raid",
        firmware_dir="raid/Broadcom/9440-8i",
        tool="storcli64",
        pci_ids=("1000:10e2",),
    )
    catalog = _catalog(product)
    rows = [
        {"vendor": "Broadcom", "model": "9440-8i", "pci_vendor_id": "1000", "pci_device_id": "10e2"}
    ]

    kept = filter_rows_by_products(rows, catalog, only=(product.key,))
    assert kept[0]["matched_label"] == "通用 9440-8i"


def test_unscoped_scan_still_hides_vendor() -> None:
    """未选产品（``only=()``）时，配了 display_vendor 的型号仍要洗厂商。

    这是用户反馈的场景：不勾选型号直接扫描，设备表不能从硬件自报厂商漏出真名。
    型号沿用设备自报（未点名产品时产品表对型号不权威），但不设 product_key（空选中不归属）。
    """
    product = ProductModel(
        model="400GS1",
        vendor="Sugon",
        display_vendor="",
        device_type="ib",
        firmware_dir="ib/Sugon/400GS1",
        tool="shcacli",
        pci_ids=("1cb8:11a2:1cb8:1c11",),
    )
    catalog = _catalog(product)
    rows = [
        {
            "vendor": "Sugon",
            "model": "400GS1",
            "pci_vendor_id": "1cb8",
            "pci_device_id": "11a2",
            "subsystem_vendor_id": "1cb8",
            "subsystem_device_id": "1c11",
        }
    ]

    kept = filter_rows_by_products(rows, catalog, only=())
    assert len(kept) == 1
    assert "product_key" not in kept[0]  # 空选中不归属（既有语义）
    assert kept[0]["matched_label"] == "400GS1"  # 厂商被隐藏，型号沿用自报


def test_unscoped_scan_strips_vendor_baked_into_reported_model() -> None:
    """未选产品且设备把厂商名**烙进型号串**时，隐藏厂商要连型号里那份真名一起洗掉。

    现场：lspci 未走 PCI 目录定名时 model="Sugon 400GS1"（厂商+型号挤在一个串里）。
    只把厂商字段洗成空不够 —— 型号里那份 "Sugon" 会照原样漏给客户。勾选同一型号时
    走的是产品表口径的干净型号（不泄漏），两条链路必须对齐。
    """
    product = ProductModel(
        model="400GS1",
        vendor="Sugon",
        display_vendor="",
        device_type="ib",
        firmware_dir="ib/Sugon/400GS1",
        tool="shcacli",
        pci_ids=("1cb8:11a2:1cb8:1c11",),
    )
    catalog = _catalog(product)
    rows = [
        {
            "vendor": "Sugon",
            "model": "Sugon 400GS1",  # 厂商名被烙进型号串
            "pci_vendor_id": "1cb8",
            "pci_device_id": "11a2",
            "subsystem_vendor_id": "1cb8",
            "subsystem_device_id": "1c11",
        }
    ]

    unscoped = filter_rows_by_products(rows, catalog, only=())
    assert unscoped[0]["matched_label"] == "400GS1"  # 型号里的 "Sugon" 也被洗掉
    # 与"勾选该型号"同一结果（对齐：两条链路都不漏真名）。
    scoped = filter_rows_by_products(rows, catalog, only=(product.key,))
    assert scoped[0]["matched_label"] == unscoped[0]["matched_label"]


def test_matched_label_is_absent_when_only_the_model_string_matched() -> None:
    """型号串命中但 PCI 对不上时**不加** matched_label（产品表不是权威）。"""
    product = _product(pci_ids=("1000:10e2",))
    catalog = _catalog(product)
    rows = [{"vendor": "Broadcom", "model": "9440-8i", "pci_vendor_id": "", "pci_device_id": ""}]
    kept = filter_rows_by_products(rows, catalog, only=(product.key,))
    assert len(kept) == 1
    assert "matched_label" not in kept[0]
    assert kept[0]["model"] == "9440-8i"  # 原始值不被改写


def test_subsystem_conflict_makes_the_row_yield() -> None:
    """同 ``vendor:device`` 的两个型号：子系统对不上的那条必须让位。

    这是"9560-8i 与 9560-16i 能分开"的全部依据 —— 退化成"仍然命中只是精度低些"，
    表内靠前的那条会立刻重新抢走设备。
    """
    i16 = _product(model="9560-16i", pci_ids=("1000:10e2:1000:4010",))
    i8 = _product(model="9560-8i", pci_ids=("1000:10e2:1000:4020",))
    catalog = _catalog(i16, i8)  # 16i 在前
    rows = [
        {
            "vendor": "Broadcom",
            "model": "MegaRAID 9560-8i 4GB",
            "pci_vendor_id": "1000",
            "pci_device_id": "10e2",
            "subsystem_vendor_id": "1000",
            "subsystem_device_id": "4020",
        }
    ]
    kept = filter_rows_by_products(rows, catalog, only=(i16.key, i8.key))
    assert len(kept) == 1
    assert kept[0]["product_key"] == i8.key


def test_product_of_row_is_none_without_catalog() -> None:
    assert product_of_row({"vendor": "x"}, None, only=()) is None


# ---------------------------------------------------------------------- #
# version_plan_of
# ---------------------------------------------------------------------- #
def test_version_plan_skips_products_without_a_chosen_version() -> None:
    first, second = _product(model="A"), _product(model="B")
    plan = version_plan_of((first, second), {first.key: "1.2.3"})
    assert plan == ((first, "1.2.3"),)


# ---------------------------------------------------------------------- #
# manifest_of_product
# ---------------------------------------------------------------------- #
def _fake_repo(manifests):
    return SimpleNamespace(load_all=lambda: tuple(manifests))


def test_manifest_of_product_matches_by_exact_source_path(tmp_path: Path) -> None:
    product = _product()
    version = "2.10.0.6"
    target = tmp_path / product.firmware_dir / version / "manifest.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x", encoding="utf-8", newline="")
    other = tmp_path / product.firmware_dir / "9.9.9" / "manifest.yaml"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("y", encoding="utf-8", newline="")

    wanted = SimpleNamespace(id="wanted", source_path=str(target))
    decoy = SimpleNamespace(id="decoy", source_path=str(other))
    repo = _fake_repo([decoy, wanted])

    found = manifest_of_product(repo, tmp_path, product, version)
    assert found is wanted


def test_manifest_of_product_returns_none_when_absent(tmp_path: Path) -> None:
    product = _product()
    repo = _fake_repo([])
    assert manifest_of_product(repo, tmp_path, product, "2.10.0.6") is None
    assert manifest_of_product(repo, None, product, "2.10.0.6") is None
    assert manifest_of_product(repo, tmp_path, product, "") is None
    assert manifest_of_product(None, tmp_path, product, "2.10.0.6") is None


def test_manifest_of_product_swallows_a_broken_repository(tmp_path: Path) -> None:
    def _boom():
        msg = "仓库完整性校验失败"
        raise RuntimeError(msg)

    repo = SimpleNamespace(load_all=_boom)
    assert manifest_of_product(repo, tmp_path, _product(), "1.0") is None


# ---------------------------------------------------------------------- #
# 不可达主机
# ---------------------------------------------------------------------- #
def test_connect_error_codes_are_the_only_unreachable_reason() -> None:
    assert "SSH_CONNECT_FAILED" in CONNECT_ERROR_CODES
    assert scan_failure_is_unreachable({"error_code": "AUTH_FAILED"}) is True
    assert scan_failure_is_unreachable({"error_code": "DEVICE_NOT_FOUND"}) is False
    assert scan_failure_is_unreachable({"error_code": ""}) is False
    assert scan_failure_is_unreachable({}) is False


def test_unreachable_host_ids_only_collects_unreachable_hosts() -> None:
    ids = unreachable_host_ids(
        [
            {"host_id": "srv-a", "error_code": "SSH_CONNECT_FAILED"},
            {"host_id": "srv-b", "error_code": "DEVICE_NOT_FOUND"},
            {"host_id": "", "error_code": "AUTH_FAILED"},
            {"host_id": "srv-c", "error_code": "SSH_DISCONNECTED"},
        ]
    )
    assert ids == {"srv-a", "srv-c"}


def test_unreachable_host_ids_is_empty_without_scan_results() -> None:
    assert unreachable_host_ids(None) == set()
    assert unreachable_host_ids([]) == set()


# ---------------------------------------------------------------------- #
# tool_priming_needed
# ---------------------------------------------------------------------- #
def _readonly_row(**overrides) -> dict:
    row = {
        "vendor": "Linkdata",
        "model": "3260-10i",
        "pci_vendor_id": "1ff2",
        "pci_device_id": "20a2",
        "pci_only": True,
    }
    row.update(overrides)
    return row


def _tool_missing_failure(host_id: str = "srv-a") -> dict:
    return {"host_id": host_id, "adapter_error_codes": [ErrorCode.TOOL_MISSING.value]}


def test_tool_priming_needed_requires_all_three_signals() -> None:
    product = _product(model="3260-10i", vendor="Linkdata", tool="ps3cli", pci_ids=("1ff2:20a2",))
    catalog = _catalog(product)
    only = (product.key,)
    rows = [_readonly_row()]
    failures = [_tool_missing_failure()]

    assert tool_priming_needed(
        scan_rows=rows, products=(product,), catalog=catalog, only=only, adapter_failures=failures
    )
    # ① 没有只读设备 → 不铺
    assert not tool_priming_needed(
        scan_rows=[_readonly_row(pci_only=False)],
        products=(product,),
        catalog=catalog,
        only=only,
        adapter_failures=failures,
    )
    # ② 产品解析不出 Adapter → 铺了也认不出来
    no_adapter = _product(model="psw-x", vendor="X", device_type="switch", tool="no-such-tool")
    assert not tool_priming_needed(
        scan_rows=rows,
        products=(no_adapter,),
        catalog=_catalog(no_adapter),
        only=(no_adapter.key,),
        adapter_failures=failures,
    )
    # ③ 只读行不属于所选产品 → 另一个厂商的 Adapter，铺了没用
    assert not tool_priming_needed(
        scan_rows=rows,
        products=(product,),
        catalog=catalog,
        only=(_product(model="X710", vendor="Intel").key,),
        adapter_failures=failures,
    )
    # ④ 失败里没有 TOOL_MISSING → 不是"缺工具"能解决的问题
    assert not tool_priming_needed(
        scan_rows=rows,
        products=(product,),
        catalog=catalog,
        only=only,
        adapter_failures=[{"host_id": "srv-a", "adapter_error_codes": ["DEVICE_NOT_FOUND"]}],
    )
    # ⑤ 没有失败明细
    assert not tool_priming_needed(
        scan_rows=rows, products=(product,), catalog=catalog, only=only, adapter_failures=()
    )


# ---------------------------------------------------------------------- #
# device_scope_row
# ---------------------------------------------------------------------- #
def test_device_scope_row_carries_the_fields_the_scope_needs(device_factory) -> None:
    device = device_factory()
    row = device_scope_row(device)
    assert row["host_id"] == "srv001"
    assert row["vendor"] == "broadcom"
    assert row["pci_vendor_id"] == "1000"
    assert row["pci_device_id"] == "10e2"
    assert row["pci_only"] is False
    # 与 GUI 的界面行同口径：lspci 只读发现才为 True
    readonly = device.model_copy(update={"metadata": {"source": "lspci"}})
    assert device_scope_row(readonly)["pci_only"] is True


# ---------------------------------------------------------------------- #
# firmware_distribution_items
# ---------------------------------------------------------------------- #
def test_firmware_distribution_items_reports_unresolvable_versions() -> None:
    product = _product()
    pairs, manifests, problems = firmware_distribution_items(
        repo=SimpleNamespace(),
        version_plan=((product, "2.10.0.6"),),
        resolve_manifest=lambda _product, _version: None,
    )
    assert pairs == ()
    assert manifests == ()
    assert len(problems) == 1
    assert "2.10.0.6" in problems[0]


def test_firmware_distribution_items_collects_items_from_the_repo(tmp_path: Path) -> None:
    product = _product()
    image = tmp_path / "9440-8i-2.10.0.6.bin"
    image.write_bytes(b"FW")
    manifest = SimpleNamespace(
        id="bcm-9440-8i-2.10.0.6",
        vendor="broadcom",
        target_version="2.10.0.6",
        identity=SimpleNamespace(models=("9440-8i",)),
        firmware=SimpleNamespace(sha256="deadbeef"),
    )
    repo = SimpleNamespace(locate=lambda _manifest: image)

    pairs, manifests, problems = firmware_distribution_items(
        repo=repo,
        version_plan=((product, "2.10.0.6"),),
        resolve_manifest=lambda _product, _version: manifest,
    )
    assert len(pairs) == 1
    paired_manifest, item = pairs[0]
    assert paired_manifest is manifest, "资源项必须与它自己的 Manifest 成对，不能串到别的型号"
    assert item.kind == "firmware"
    assert item.remote_name.startswith("bcm-9440-8i-2.10.0.6__")
    assert manifests == (manifest,)
    assert problems == ()


def test_firmware_distribution_items_flags_missing_images(tmp_path: Path) -> None:
    """manifest 指向的镜像不存在 → 必须点名（静默少传一个文件最难查）。"""
    product = _product()
    manifest = SimpleNamespace(
        id="m1",
        vendor="broadcom",
        target_version="1.0",
        identity=SimpleNamespace(models=("9440-8i",)),
        firmware=SimpleNamespace(sha256="x"),
    )
    repo = SimpleNamespace(locate=lambda _manifest: tmp_path / "nope.bin")
    pairs, manifests, problems = firmware_distribution_items(
        repo=repo,
        version_plan=((product, "1.0"),),
        resolve_manifest=lambda _product, _version: manifest,
    )
    assert pairs == ()
    assert len(manifests) == 1
    assert any("缺失" in problem for problem in problems)


# ---------------------------------------------------------------------- #
# product_tool_items
# ---------------------------------------------------------------------- #
def test_product_tool_items_takes_tools_from_the_library(tmp_path: Path) -> None:
    library = tmp_path / "tools"
    library.mkdir()
    (library / "storcli64").write_bytes(b"#!/bin/sh\n")
    manifest = SimpleNamespace(id="m1", upgrade=SimpleNamespace(tool="storcli64"))

    items, problems, owners = product_tool_items(tmp_path, [manifest])
    assert [item.remote_name for item in items] == ["storcli64"]
    assert owners == {"storcli64": ("m1",)}
    assert problems == ()


def test_product_tool_items_names_the_missing_tool(tmp_path: Path) -> None:
    manifest = SimpleNamespace(id="m1", upgrade=SimpleNamespace(tool="ps3cli"))
    items, problems, owners = product_tool_items(tmp_path, [manifest])
    assert items == ()
    assert owners == {}
    assert any("ps3cli" in problem and "工具库" in problem for problem in problems)


def test_product_tool_items_flags_manifests_without_a_tool(tmp_path: Path) -> None:
    manifest = SimpleNamespace(id="m1", upgrade=SimpleNamespace(tool=""))
    items, problems, owners = product_tool_items(tmp_path, [manifest])
    assert items == ()
    assert owners == {}
    assert any("未登记管理工具" in problem for problem in problems)


# ---------------------------------------------------------------------- #
# scoped_distribution
# ---------------------------------------------------------------------- #
def _firmware_item(tmp_path: Path, name: str = "fw.bin") -> DistributionItem:
    path = tmp_path / name
    path.write_bytes(b"FW")
    return DistributionItem(kind="firmware", local_path=path, remote_name=name, sha256="x")


def test_scoped_distribution_only_sends_to_hosts_that_have_the_card(
    tmp_path: Path, device_factory, manifests
) -> None:
    """有该型号的机器拿到固件，没有的进 skipped（省带宽的关键一步）。"""
    matching = device_factory(host_id="srv-a", device_id="d-a", pci_address="0000:3b:00.0")
    other = device_factory(
        host_id="srv-b",
        device_id="d-b",
        pci_address="0000:3c:00.0",
        model="X710",
        pci_vendor_id="8086",
        pci_device_id="1572",
        board_id="BD99",
    )
    hosts = [_host("srv-a"), _host("srv-b")]
    fw = _firmware_item(tmp_path)

    items, by_host, skipped = scoped_distribution(
        hosts=hosts,
        known_devices={"srv-a": [matching], "srv-b": [other]},
        firmware_pairs=((manifests[0], fw),),
        manifests=tuple(manifests),
        tool_items=(),
    )
    assert items == (fw,)
    assert by_host["srv-a"] == (fw,)
    assert by_host["srv-b"] == ()
    assert skipped == ("srv-b",)


def test_scoped_distribution_broadcasts_when_devices_are_unknown(tmp_path: Path, manifests) -> None:
    """判不出范围时**多送**：没扫过的机器拿整批，绝不漏送。"""
    hosts = [_host("srv-a")]
    fw = _firmware_item(tmp_path)
    tool = _tool_item(tmp_path, "storcli64")

    items, by_host, skipped = scoped_distribution(
        hosts=hosts,
        known_devices={},
        firmware_pairs=((manifests[0], fw),),
        manifests=tuple(manifests),
        tool_items=(tool,),
    )
    assert items == (fw, tool)
    assert by_host["srv-a"] == (fw, tool)
    assert skipped == ()


def test_scoped_distribution_sends_tools_only_where_the_card_is(
    tmp_path: Path, device_factory, manifests
) -> None:
    """厂商 CLI 跟着它的卡走：只插 Broadcom 卡的机器不该收到 ps3cli。"""
    matching = device_factory(host_id="srv-a", device_id="d-a")
    storcli = _tool_item(tmp_path, "storcli64")
    ps3cli = _tool_item(tmp_path, "ps3cli")
    fw = _firmware_item(tmp_path)
    manifest = manifests[0]
    owners = {"storcli64": (str(manifest.id),), "ps3cli": ("other-fw",)}

    _items, by_host, _skipped = scoped_distribution(
        hosts=[_host("srv-a")],
        known_devices={"srv-a": [matching]},
        firmware_pairs=((manifest, fw),),
        manifests=(manifest,),
        tool_items=(storcli, ps3cli),
        tool_owners=owners,
    )
    names = [item.remote_name for item in by_host["srv-a"]]
    assert "storcli64" in names
    assert "ps3cli" not in names


def test_scoped_distribution_keeps_tools_without_a_known_owner(
    tmp_path: Path, device_factory, manifests
) -> None:
    """判不出主人时**保留**该工具 —— 宁可多送，不可漏送。"""
    matching = device_factory(host_id="srv-a", device_id="d-a")
    orphan = _tool_item(tmp_path, "mystery-cli")
    fw = _firmware_item(tmp_path)
    _items, by_host, _skipped = scoped_distribution(
        hosts=[_host("srv-a")],
        known_devices={"srv-a": [matching]},
        firmware_pairs=((manifests[0], fw),),
        manifests=tuple(manifests),
        tool_items=(orphan,),
        tool_owners={},
    )
    assert orphan in by_host["srv-a"]


def test_scoped_distribution_skips_hosts_with_no_matching_firmware(
    tmp_path: Path, device_factory, manifests
) -> None:
    """固件对不上时，**连工具都不发** —— 固件决定谁是接收方，工具只是搭车。

    （这与"这台机器上有没有该卡"是同一件事：没有该卡就没有它的固件，也就没有它的工具。）
    """
    other = device_factory(
        host_id="srv-b",
        device_id="d-b",
        model="X710",
        pci_vendor_id="8086",
        pci_device_id="1572",
        board_id="BD99",
    )
    fw = _firmware_item(tmp_path)
    orphan = _tool_item(tmp_path, "mystery-cli")
    _items, by_host, skipped = scoped_distribution(
        hosts=[_host("srv-b")],
        known_devices={"srv-b": [other]},
        firmware_pairs=((manifests[0], fw),),
        manifests=tuple(manifests),
        tool_items=(orphan,),
        tool_owners={},
    )
    assert by_host["srv-b"] == ()
    assert skipped == ("srv-b",)
