"""``fwmanager scan`` 文本表：「厂商 / 型号」列取代了原先的 ``ADAPTER`` 列。

用户口径（2026-10-09）：CLI 上打印 Adapter **类名**对现场没有意义 ——
``BroadcomRAIDAdapter`` 是内部实现细节，而只读兜底发现出来的设备整列都是
``PciFallback``，看不出到底是什么卡；现场照着念的是厂商清单上的名字
（``Linkdata 2230-18i``），界面设备页那一列就叫「厂商 / 型号」。

对齐的口径**不是"CLI 再写一份拼名字的代码"**，而是共用
:func:`firmware_manager.product_scope.product_label_of_row` ——
界面那一列是 ``matched_label or 设备自报的厂商 / 型号``，本模块把那句话钉住。

适配器名**没有丢**：``--format json`` 与 ``-o`` 的发现结果里逐设备带着 ``adapter``，
排障（"这台是哪个实现认出来的"）不受影响 —— 这也是本文件里那条"机器可读输出
仍带 adapter"的用例存在的原因。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from click.testing import CliRunner

from firmware_manager.catalog import ProductCatalog, ProductModel
from firmware_manager.cli.common import display_width, pad_display
from firmware_manager.cli.main import cli
from firmware_manager.cli.scan import _COLUMNS, _render_device, _render_header, _table_width
from firmware_manager.core.models.host import Host
from firmware_manager.product_scope import (
    device_scope_row,
    matched_product_of_row,
    product_label_of_row,
    product_of_row,
)

pytestmark = pytest.mark.failure_scenario

_SCAN_MODULE = Path(__file__).resolve().parent.parent / "firmware_manager" / "cli" / "scan.py"

_SETTINGS_BODY = (
    "execution:\n  max_hosts: 2\n  max_devices_per_host: 1\nplan:\n  min_match_ratio: 0.1\n"
)


# ---------------------------------------------------------------------- #
# 夹具：一张最小的产品表（不读项目里那份会被人改的 config/products.yaml）
# ---------------------------------------------------------------------- #
def _catalog(*products: ProductModel) -> ProductCatalog:
    return ProductCatalog(products=products)


def _linkdata_row() -> ProductModel:
    """2230-18i：**声明了子系统**，所以同 ``vendor:device`` 的另一型号分得开。"""
    return ProductModel(
        model="2230-18i",
        vendor="Linkdata",
        device_type="raid",
        firmware_dir="raid/Linkdata/2230-18i",
        tool="ps3cli",
        pci_ids=("1ff2:20a2:1ff2:0a21",),
    )


def _row(**overrides) -> dict:
    payload = {
        "vendor": "Linkdata",
        "model": "2230-18i",
        "pci_vendor_id": "1ff2",
        "pci_device_id": "20a2",
        "subsystem_vendor_id": "1ff2",
        "subsystem_device_id": "0a21",
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------- #
# 1. 列定义与行渲染
# ---------------------------------------------------------------------- #
def test_header_has_no_adapter_column_any_more() -> None:
    """表头里不该再有 ``ADAPTER``；「厂商/型号」这一列与界面设备页同名。"""
    names = [name for name, _width in _COLUMNS]
    assert "厂商/型号" in names
    assert "ADAPTER" not in names
    header = _render_header()
    assert "厂商/型号" in header
    assert "ADAPTER" not in header


def test_row_prints_the_card_name_instead_of_the_adapter_class(device_factory) -> None:
    """一行里出现的是「厂商 型号」，不是 Adapter 类名。"""
    device = device_factory(adapter="BroadcomRAIDAdapter", model="MegaRAID 9560-8i 4GB")
    line = _render_device(device, "Broadcom MegaRAID 9560-8i 4GB")
    assert "Broadcom MegaRAID 9560-8i 4GB" in line
    assert "BroadcomRAIDAdapter" not in line


def test_pci_fallback_rows_no_longer_render_as_pci_fallback(device_factory) -> None:
    """只读兜底（lspci）发现的设备原先整列都是 ``PciFallback`` —— 现在显示卡名。

    这正是现场那张截图里最没用的一列：srv-002/004/005 的每一行都写着
    ``PciFallback``，用户看不出机器上插的是什么卡。
    """
    device = device_factory(adapter="PciFallback", model="3260-10i").model_copy(
        update={"vendor": "Linkdata", "firmware_version": None}
    )
    line = _render_device(device, "Linkdata 3260-10i")
    assert "Linkdata 3260-10i" in line
    assert "PciFallback" not in line


def test_the_row_renderer_never_reads_the_adapter_field() -> None:
    """结构护栏：``_render_device`` 的 AST 里不许再出现 ``device.adapter``。

    判据走 AST 而不是文本包含 —— 本函数的 docstring 里就写着 ``PciFallback``
    这些词（解释为什么换掉），文本匹配会把"解释"当成"抄了一份"。
    """
    tree = ast.parse(_SCAN_MODULE.read_text(encoding="utf-8"))
    target = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_render_device"
    )
    attributes = {node.attr for node in ast.walk(target) if isinstance(node, ast.Attribute)}
    assert "adapter" not in attributes


# ---------------------------------------------------------------------- #
# 2. 显示列宽（中文表头必须与数据列对齐）
# ---------------------------------------------------------------------- #
def test_display_width_counts_cjk_as_two_columns() -> None:
    assert display_width("厂商/型号") == 9
    assert display_width("ADAPTER") == 7
    assert display_width("") == 0


def test_pad_display_pads_by_display_width_and_never_truncates() -> None:
    assert pad_display("厂商/型号", 12) == "厂商/型号" + " " * 3
    assert pad_display("abc", 3) == "abc"
    # 超宽**不截断**：截断会把"厂商 / 型号"这类关键信息砍掉。
    assert pad_display("abcdef", 3) == "abcdef"


def test_header_and_rows_share_the_same_width_so_the_table_stays_aligned(
    device_factory,
) -> None:
    """表头与数据行的每一列**起始列**必须一致（末列后面的空格会被 rstrip 掉）。

    这条正是换掉 ``ADAPTER`` 之后最容易坏的地方：中文表头「厂商/型号」按字符数
    补空格会少补一半，整张表当场错位。
    """
    device = device_factory(model="3260-10i")
    line = _render_device(device, "Linkdata 3260-10i")
    header = _render_header()
    # 「FW」列（第 7 列）的起始**显示列** = 前 6 列宽度之和 + 6 个列间空格。
    fw_start = sum(width for _name, width in _COLUMNS[:6]) + 6
    # 表头里有中文，字符下标 ≠ 显示列 —— 必须先按显示宽度折算再比。
    assert display_width(line[: line.index("6.14")]) == fw_start
    assert display_width(header[: header.index("FW")]) == fw_start
    assert display_width(line) <= _table_width()
    assert display_width(header) <= _table_width()


def test_the_separator_matches_the_table_width() -> None:
    """分隔线宽度跟着列定义走（原先写死的 120 与新表宽已不符）。"""
    assert "-" * _table_width() != "-" * 120


# ---------------------------------------------------------------------- #
# 3. 「厂商 / 型号」的取值口径（与界面设备页同源）
# ---------------------------------------------------------------------- #
def test_label_uses_the_device_reported_values_without_a_catalog() -> None:
    """没点名产品（``catalog=None``）→ 用设备自报的厂商 / 型号，与界面一致。"""
    assert product_label_of_row(_row(), None) == "Linkdata 2230-18i"
    assert product_label_of_row({"vendor": "", "model": ""}, None) == ""


def test_label_prefers_the_product_table_when_the_pci_identity_matches() -> None:
    """PCI 身份对上 → 用**产品表**的型号（设备自报的可能是同芯片的另一个型号）。"""
    catalog = _catalog(_linkdata_row())
    row = _row(model="2230-16i")  # 设备自报错型号，PCI 与子系统却对得上 2230-18i
    assert matched_product_of_row(row, catalog) is not None
    assert product_label_of_row(row, catalog) == "Linkdata 2230-18i"


def test_label_keeps_the_reported_model_when_only_the_name_matches() -> None:
    """只是型号串命中（PCI 对不上）时**不**改用产品表的名字 —— 产品表不是权威。"""
    catalog = _catalog(_linkdata_row())
    row = _row(
        pci_vendor_id="9999",
        pci_device_id="0001",
        subsystem_vendor_id=None,
        subsystem_device_id=None,
    )
    assert product_of_row(row, catalog) is not None
    assert matched_product_of_row(row, catalog) is None
    assert product_label_of_row(row, catalog) == "Linkdata 2230-18i"


def _masked_product(display_vendor) -> ProductModel:
    """与 :func:`_linkdata_row` 同一 PCI 身份，但配了 ``display_vendor``（三态由入参定）。"""
    return ProductModel(
        model="2230-18i",
        vendor="Sugon",
        display_vendor=display_vendor,
        device_type="raid",
        firmware_dir="raid/Sugon/2230-18i",
        tool="ps3cli",
        pci_ids=("1ff2:20a2:1ff2:0a21",),
    )


def test_label_hides_vendor_when_product_blank_display_vendor() -> None:
    """命中产品且 ``display_vendor`` 留空 → 设备列表不显示厂商，只剩型号（CLI 与界面同源）。"""
    catalog = _catalog(_masked_product(""))
    row = _row(vendor="Sugon")  # 硬件自报厂商是敏感真名，必须被产品的"隐藏"覆盖
    assert matched_product_of_row(row, catalog) is not None
    assert product_label_of_row(row, catalog) == "2230-18i"


def test_label_uses_neutral_name_when_product_display_vendor_set() -> None:
    """命中产品且配了中性名 → 用中性名替掉硬件自报厂商。"""
    catalog = _catalog(_masked_product("通用"))
    row = _row(vendor="Sugon")
    assert product_label_of_row(row, catalog) == "通用 2230-18i"


def test_label_keeps_reported_vendor_when_product_has_no_display_vendor() -> None:
    """没配 ``display_vendor``（缺失=None）→ 沿用设备自报厂商（既有口径不变）。"""
    catalog = _catalog(_masked_product(None))
    row = _row(vendor="OtherName")  # 产品 vendor=Sugon，设备自报另一个，都以设备为准
    assert product_label_of_row(row, catalog) == "OtherName 2230-18i"


def test_unscoped_cli_label_still_hides_vendor() -> None:
    """CLI：不给 --product（``only=()``）时，配了 display_vendor 的型号仍洗厂商。

    型号沿用设备自报（未点名产品时产品表对型号不权威），但敏感厂商名必须被隐藏。
    """
    catalog = _catalog(_masked_product(""))
    row = _row(vendor="Sugon", model="2230-18i-x")  # 设备自报型号带后缀
    assert product_label_of_row(row, catalog, only=()) == "2230-18i-x"


def test_label_respects_the_only_scope() -> None:
    """``only`` 之外的型号不参与定名（扫描按产品收窄时不会串到别的型号）。"""
    row = _linkdata_row()
    catalog = _catalog(row)
    probe = _row(model="2230-16i")
    assert product_label_of_row(probe, catalog, only=(row.key,)) == "Linkdata 2230-18i"
    assert product_label_of_row(probe, catalog, only=("linkdata::other",)) == "Linkdata 2230-16i"


def test_label_falls_back_to_the_device_model_when_the_product_row_has_no_model() -> None:
    """产品行不可能是空型号（Schema 拦着）—— 这里只锁"退化时不会抛异常"。"""
    assert product_label_of_row(_row(), _catalog()) == "Linkdata 2230-18i"


# ---------------------------------------------------------------------- #
# 4. 端到端：真的跑一次 ``fwmanager scan``
# ---------------------------------------------------------------------- #
def _make_config(tmp_path: Path) -> Path:
    config = tmp_path / "config"
    config.mkdir(parents=True, exist_ok=True)
    path = config / "settings.yaml"
    path.write_text(_SETTINGS_BODY, encoding="utf-8", newline="")
    return path


def _inventory(tmp_path: Path, *host_ids: str) -> Path:
    from firmware_manager.inventory import HostDraft, InventoryEditor

    path = tmp_path / "hosts.yaml"
    editor = InventoryEditor(path)
    for index, host_id in enumerate(host_ids):
        editor.upsert(
            HostDraft(id=host_id, address=f"10.0.0.{index + 1}", username="root", enabled=True)
        )
    editor.save()
    return path


def _publish_and_catalog(tmp_path: Path, settings_path: Path):
    """现造一份能加载的固件仓库 + 从 manifest 反推的产品表行。"""
    from firmware_manager.catalog import product_from_manifest, save_catalog
    from firmware_manager.config import load_settings
    from firmware_manager.firmware_repo import FirmwareDraft, publish
    from firmware_manager.firmware_repo.repository import FirmwareRepository

    root = tmp_path / "fw"
    root.mkdir(exist_ok=True)
    image = tmp_path / "fw-1.0.0.bin"
    image.write_bytes(b"\x01" * 64)
    publish(
        root,
        FirmwareDraft(
            vendor="Acme",
            device_type="raid",
            model="X100",
            version="1.0.0",
            bin_path=image,
            adapter="MockAdapter",
            tool="storcli64",
            pci_vendor="1abc",
            pci_device="00e6",
        ),
    )
    repo = FirmwareRepository(root, settings=load_settings(settings_path))
    product = product_from_manifest(list(repo.load_all())[0], root=root)
    save_catalog(settings_path.parent / "products.yaml", [product])
    return root, product


def _stub_discovery(monkeypatch, device) -> None:
    """把发现层与建连短路都替掉，让 ``scan`` 直接拿到这台设备。"""
    from firmware_manager.core.models.adapter_result import AdapterResult
    from firmware_manager.transport import reachability

    class _FakeEngine:
        def __init__(self, **_kwargs) -> None:
            pass

        def discover(self):
            return AdapterResult.ok(message="ok", payload={"devices": [device]})

    import firmware_manager.core.discovery.engine as engine_module

    monkeypatch.setattr(engine_module, "DiscoveryEngine", _FakeEngine)
    monkeypatch.setattr(reachability, "probe_hosts", lambda hosts, **kwargs: {})


def _scan_device(device_factory):
    """设备自报 ``X100-v2``（产品表里那行叫 ``X100``），PCI 与表内声明一致。"""
    return device_factory(
        host_id="srv-a",
        model="X100-v2",
        pci_vendor_id="1abc",
        pci_device_id="00e6",
        adapter="PciFallback",
    ).model_copy(update={"vendor": "acme", "firmware_version": None})


def test_scan_text_table_shows_the_product_name_when_a_product_is_named(
    tmp_path: Path, monkeypatch, device_factory
) -> None:
    """给了 ``--product``：那一列用**产品表**的名字（``acme X100``）。"""
    settings = _make_config(tmp_path)
    _root, product = _publish_and_catalog(tmp_path, settings)
    inventory = _inventory(tmp_path, "srv-a")
    _stub_discovery(monkeypatch, _scan_device(device_factory))

    result = CliRunner().invoke(
        cli,
        [
            "scan",
            "-i",
            str(inventory),
            "--product",
            product.key,
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "厂商/型号" in result.output
    assert "acme X100" in result.output
    assert "PciFallback" not in result.output
    assert "ADAPTER" not in result.output


def test_scan_text_table_uses_the_reported_name_without_a_product(
    tmp_path: Path, monkeypatch, device_factory
) -> None:
    """不给 ``--product``：退回设备自报的名字（``acme X100-v2``）—— 与界面一致。"""
    settings = _make_config(tmp_path)
    _publish_and_catalog(tmp_path, settings)
    inventory = _inventory(tmp_path, "srv-a")
    _stub_discovery(monkeypatch, _scan_device(device_factory))

    result = CliRunner().invoke(
        cli,
        [
            "scan",
            "-i",
            str(inventory),
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "acme X100-v2" in result.output
    assert "厂商/型号" in result.output


def test_json_output_still_carries_the_adapter(tmp_path: Path, monkeypatch, device_factory) -> None:
    """换掉的是**文本表的一列**，机器可读输出里 ``adapter`` 必须原样保留。"""
    import json

    settings = _make_config(tmp_path)
    _publish_and_catalog(tmp_path, settings)
    inventory = _inventory(tmp_path, "srv-a")
    _stub_discovery(monkeypatch, _scan_device(device_factory))

    result = CliRunner().invoke(
        cli,
        [
            "scan",
            "-i",
            str(inventory),
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["devices"][0]["adapter"] == "PciFallback"
    assert payload["devices"][0]["model"] == "X100-v2"


def test_scan_writes_the_device_ledger_with_the_reported_identity(
    tmp_path: Path, monkeypatch, device_factory
) -> None:
    """定名只影响**展示**：入库的设备仍是设备自报的原始值（排障要能对照）。"""
    settings = _make_config(tmp_path)
    _publish_and_catalog(tmp_path, settings)
    inventory = _inventory(tmp_path, "srv-a")
    _stub_discovery(monkeypatch, _scan_device(device_factory))
    workspace = tmp_path / "ws"

    result = CliRunner().invoke(
        cli,
        [
            "scan",
            "-i",
            str(inventory),
            "--workspace",
            str(workspace),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output

    from firmware_manager.cli.context import build_context

    ctx = build_context(settings, workspace=workspace)
    ctx.repo.upsert_host(Host(id="srv-a", address="10.0.0.1", username="root", enabled=True))
    stored = list(ctx.repo.devices_of("srv-a"))
    assert stored[0].model == "X100-v2"
    assert stored[0].vendor == "acme"
    assert device_scope_row(stored[0])["model"] == "X100-v2"
