"""``enabled``：产品表里**长期停用**的一等字段（2026-10-15 用户口径）。

上一轮只做了一件"补救"：注释掉 ``products.yaml`` 里的型号后，设备页把那张卡默认藏起来
（见 ``test_device_page_unregistered_filter.py``）。本轮把停用做成**数据层的字段**，因为
注释这条载体本身靠不住：

* 本表会被工具**整体重写**（``backfill_pci_ids`` 的 PCI 回填、上传固件关联厂商工具都会调
  ``save_catalog``），任何一次重写都把 ``#`` 注释行**永久抹掉** —— "停用"会在用户完全
  不知情时失效，那张卡又回到设备页与下拉里；
* 注释还让"停用的型号"与"从未登记的型号"在数据上**长得一模一样**，任何一层都筛不出
  它 —— 而字段能让下拉、反查、PCI 目录、计划都在数据层拿同一个判据。

所以 ``enabled: false`` 的语义是：**这一行仍然在表里**（身份、固件目录、工具声明都不丢，
往返保真），但不参与本轮：

① 产品下拉里没有它（:attr:`ProductCatalog.enabled_products`）；
② 设备 → 产品反查不命中它（``find_device_product`` / ``match_device`` 的候选池）；
③ PCI 身份目录不含它（``PciCatalog.from_catalog_file``）—— 否则已停用的卡仍会被命名成
   那个型号并拿到目标版本；
④ 设备页把它归入"未在册"默认隐藏，提示语**只说"未登记"**，不提它是停用的；
⑤ 启动日志不列停用型号名单（:meth:`MainWindow._reload_catalog`），PCI 回填那句
   「已自动同步 PCI ID：…」的型号名单里也没有它（回填照做，只是不说）；
⑥ 停用行的配置矛盾（``adapter`` 与解析结果对不上）**不记 problem** —— 那一行本轮
   不执行，而 problem 会把型号名字逐条打进日志；
⑦ CLI ``--product`` 点名它也只说"不受支持"，与从未登记过的键共用一句话 ——
   连报错都反推不出"表里哪一行被停了"（上一版这里会说"已停用 + enabled: false"，
   等于把同一批型号在命令行上又列了一遍）；
⑧ **固件仓库里没删干净的包也不得露面**（用户 2026-10-15 追加：“即使固件仓库未删除，
   已停用的产品就不要显示在任何地方”）：GUI 体检不再逐条打印仓库的原始 manifest
   清单，「查看产品型号与固件」汇总行的固件包个数只算启用行目录下的那些，
   小白向导 ``tools/easy.py doctor`` 那份清单则按目录筛掉停用行 —— 以前这三处
   按“盘上有什么”说话，于是停用的型号连版本号一起回到界面上。

界面上**不出现「停用」这两个字**（用户 2026-10-15 口径）：停用的产品在任何地方都不
该出现，包括"另有 N 个型号已停用、请改回 true"这类**解释它为什么不在这里**的话——
那等于把同一批型号换个形式又列了一遍（连名字也列了一遍）。命令行也不例外。
字段怎么用只写在 ``products.yaml`` 的表头注释与用户手册里。

取值上**一律 fail-open**：字段缺失 = 启用；写成认不出的值也按启用处理并记一条 problem。
把 ``enabled: fasle`` 这种笔误猜成"停用"，会让一批真实的卡静默从范围里消失 —— 那是本项目
最忌讳的方向（对照发现层的三条铁律）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.catalog import (
    ProductCatalog,
    ProductModel,
    load_catalog,
    save_catalog,
)
from firmware_manager.product_scope import (
    product_of_row,
    split_unregistered_rows,
)

pytestmark = pytest.mark.failure_scenario

#: 一张三行表：在册的 2230-16i、**停用**的 9560-16i、以及压根没登记的族。
_PRODUCTS = """\
version: 1
products:
- model: 2230-16i
  vendor: Linkdata
  device_type: hba
  firmware_dir: hba/Linkdata/2230-16i
  tool: ps3cli
  pci_ids:
  - 1ff2:20a2
- model: 9560-16i
  vendor: broadcom
  enabled: false
  device_type: raid
  firmware_dir: raid/broadcom/9560-16i
  tool: storcli64
  pci_ids:
  - 1000:10e2:1000:4000
"""


@pytest.fixture(scope="module")
def products_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("enabled") / "products.yaml"
    path.write_text(_PRODUCTS, encoding="utf-8", newline="")
    return path


def _hba_row(**overrides) -> dict:
    """srv-003 那张在册 HBA。"""
    row = {
        "host_id": "srv-003",
        "device_id": "d-0000_81_00_0",
        "pci_address": "0000:81:00.0",
        "device_type": "hba",
        "vendor": "Linkdata",
        "model": "2230-16i",
        "firmware_version": "2.10.0.6",
        "pci_vendor_id": "1ff2",
        "pci_device_id": "20a2",
        "subsystem_vendor_id": "",
        "subsystem_device_id": "",
    }
    row.update(overrides)
    return row


def _raid_row(**overrides) -> dict:
    """srv-001 那张**已停用**型号对应的卡（PCI 在表里，只是那一行被停了）。"""
    row = {
        "host_id": "srv-001",
        "device_id": "d-0000_66_00_0",
        "pci_address": "0000:66:00.0",
        "device_type": "raid",
        "vendor": "broadcom",
        "model": "MegaRAID 9560-16i",
        "firmware_version": "5.10",
        "pci_vendor_id": "1000",
        "pci_device_id": "10e2",
        "subsystem_vendor_id": "1000",
        "subsystem_device_id": "4000",
    }
    row.update(overrides)
    return row


def _unregistered_row() -> dict:
    """IB 那张卡：表里**连停用的行都没有**（与 _raid_row 对照，喂未在册那堆）。"""
    return _hba_row(
        host_id="srv-06",
        device_type="ib",
        vendor="Sugon",
        model="I400GS1-1380-A",
        pci_vendor_id="1cb8",
        pci_device_id="11a2",
        subsystem_vendor_id="1cb8",
        subsystem_device_id="1c11",
    )


def _product(**overrides) -> ProductModel:
    payload = {
        "model": "X100",
        "vendor": "acme",
        "device_type": "hba",
        "firmware_dir": "hba/acme/X100",
        "tool": "storcli64",
        "pci_ids": ("1abc:00e6",),
    }
    payload.update(overrides)
    return ProductModel(**payload)


# ====================================================================== #
# 一、读表：缺省、串写法、认不出来的值
# ====================================================================== #
@pytest.mark.parametrize(
    ("raw", "expected", "want_problem"),
    [
        pytest.param("", True, False, id="缺字段=启用"),
        pytest.param("enabled: false", False, False, id="原生布尔"),
        pytest.param("enabled: true", True, False, id="显式启用"),
        pytest.param("enabled: 'no'", False, False, id="引号里的 no"),
        pytest.param("enabled: Off", False, False, id="大小写不敏感"),
        pytest.param("enabled: fasle", True, True, id="笔误按启用并记 problem"),
        pytest.param("enabled: 停用", True, True, id="中文取值按启用并记 problem"),
    ],
)
def test_reading_the_enabled_field_is_fail_open(
    tmp_path: Path, raw: str, expected: bool, want_problem: bool
) -> None:
    """``enabled`` 的取值口径：**认不出来就启用**，但要把这句话还给用户。

    猜成"停用"的代价是一批真实卡从范围里静默消失；猜成"启用"的代价只是多显示一行、
    并且 problem 会当场说明"这一行的 enabled 我读不懂"。方向必须是后者。
    """
    body = "- model: X100\n  vendor: acme\n  device_type: hba\n  firmware_dir: hba/acme/X100\n"
    if raw:
        body += f"  {raw}\n"
    path = tmp_path / "products.yaml"
    path.write_text(f"version: 1\nproducts:\n{body}", encoding="utf-8", newline="")

    catalog = load_catalog(path)

    assert catalog.products[0].enabled is expected
    assert bool(catalog.problems) is want_problem
    if want_problem:
        assert any("enabled" in item for item in catalog.problems)


def test_a_non_boolean_value_passed_to_the_model_is_rejected() -> None:
    """``ProductModel(enabled="no")`` 必须当场拒绝。

    ``"no"`` 是非空串 → 真值，不拦就等于"写着停用却照样刷"。串洗成布尔是 ``load_catalog``
    的职责（:func:`_read_enabled`），字段本身只认真布尔。
    """
    with pytest.raises(ValueError, match="enabled"):
        _product(enabled="no")


def test_a_disabled_row_keeps_its_name_out_of_the_problems(tmp_path: Path) -> None:
    """行被停用时，连“这行配置写矛盾了”那条 problem 也不把型号名字打进日志。

    problem 是逐条打进界面日志的（``gui/main.py`` 的 ``⚠ 产品型号配置表：…``），
    名字一旦进去，“停用的产品不得在任何地方出现”就破了。而那一行本轮根本不执行，
    写错了也不会有“表里写 A、实际跑 B”，静音不丢任何执行期信息；改回 true
    下一轮读表就会照常报出来（本条同时钉住这个正向对照）。
    """
    body = (
        "version: 1\nproducts:\n"
        "- model: X100\n  vendor: acme\n  device_type: raid\n"
        "  firmware_dir: raid/acme/X100\n  tool: storcli64\n  adapter: NO_SUCH_ADAPTER\n"
    )

    def _load(tail: str) -> tuple[str, ...]:
        path = tmp_path / ("products.yaml" if not tail else "products_disabled.yaml")
        path.write_text(body + tail, encoding="utf-8", newline="")
        return load_catalog(path).problems

    enabled_problems = _load("")
    assert any("X100" in item for item in enabled_problems), enabled_problems
    assert _load("  enabled: false\n") == ()


# ====================================================================== #
# 二、落盘：停用要留得住，启用不许把表撑长
# ====================================================================== #
def test_disabled_survives_a_full_save_catalog_roundtrip(tmp_path: Path) -> None:
    """这一条就是 ``enabled`` 存在的理由：本表被工具整体重写之后，停用**还在**。

    ``save_catalog`` 是 ``backfill_pci_ids``（PCI 回填）与「上传固件关联工具」的落盘出口，
    手工 ``#`` 注释行从这里过一趟就永久没了 —— 于是"停用"会静默失效。字段过一趟不变。
    """
    catalog = ProductCatalog(products=(_product(enabled=False), _product(model="Y200")))
    path = tmp_path / "config" / "products.yaml"

    save_catalog(path, catalog)
    text = path.read_text(encoding="utf-8")
    reloaded = load_catalog(path)

    assert "enabled: false" in text
    assert [item.enabled for item in reloaded] == [False, True]
    # 启用行**不写**这个字段：给每一行都加 ``enabled: true`` 会把表撑长一倍，
    # 却淹没真正需要被看见的那几行。（只数**字段行**：表头说明里本来就要提这个字段。）
    field_lines = [line for line in text.splitlines() if line.strip().startswith("enabled:")]
    assert field_lines == ["  enabled: false"]


def test_pci_backfill_does_not_revive_a_disabled_model(tmp_path: Path) -> None:
    """回填 PCI 身份会整体重写本表 —— 它不许顺手把停用的行改成启用，也不许抹掉那一行。

    停用是"要不要管这张卡"，回填是"这条身份声明补全了没"，两件事不该互相夹带。
    而"整体重写"最大的风险是把停用的行当杂数据丢了 —— 那等于把停用改成删除
    （身份、固件目录、工具声明一起没，改回 true 也回不来）。所以这一条同时钉
    "行还在、身份补上了、enabled 仍是 false"三点。

    返回值另钉一点：它是界面那句「已自动同步 PCI ID：{型号名单}」的唯一素材，
    所以停用的型号名字不得出现在里面（回填照做，只是不说）。
    """
    from types import SimpleNamespace

    from firmware_manager.catalog import backfill_pci_ids

    product = _product(enabled=False, pci_ids=())
    sibling = _product(model="Y200", firmware_dir="hba/acme/Y200", pci_ids=())
    path = tmp_path / "products.yaml"
    save_catalog(path, ProductCatalog(products=(product, sibling)))
    root = tmp_path / "fw"
    manifests = []
    for item in (product, sibling):
        source = root / item.firmware_dir / "1.0.0" / "manifest.yaml"
        source.parent.mkdir(parents=True)
        source.write_text("manifest_version: 1\n", encoding="utf-8", newline="")
        manifests.append(
            SimpleNamespace(
                source_path=str(source),
                vendor="acme",
                device_type=SimpleNamespace(value="hba"),
                identity=SimpleNamespace(
                    pci=[
                        SimpleNamespace(
                            vendor="1abc", device="00e6", subvendor=None, subdevice=None
                        )
                    ],
                    models=[],
                ),
            ),
        )

    updated = backfill_pci_ids(path, root, manifests=tuple(manifests))

    after = load_catalog(path)
    assert [item.model for item in after] == ["X100", "Y200"], "停用行被回填弄丢了"
    assert after.products[0].enabled is False
    assert after.products[0].pci_ids == ("1abc:00e6",)
    assert after.products[1].pci_ids == ("1abc:00e6",)
    # 名单里只有启用的那一条：停用的型号连名字都不该出现在界面上。
    assert updated == ("acme Y200（HBA）",), updated


# ====================================================================== #
# 三、匹配与发现口径：停用的行进不了候选池
# ====================================================================== #
def test_disabled_row_matches_no_device_even_by_pci(products_path: Path) -> None:
    """PCI 身份逐字对上也不算命中 —— 停用就是"这张卡本轮不归我管"。

    注意 ``_raid_row`` 的 PCI 与表里那条四段式声明**完全一致**：如果只在展示层过滤，
    这一行会被认成 9560-16i 并拿到目标版本，界面上就出现"停用了却还能刷"。
    """
    catalog = load_catalog(products_path)

    assert (
        catalog.find_device_product(
            vendor="broadcom",
            model="MegaRAID 9560-16i",
            pci_vendor_id="1000",
            pci_device_id="10e2",
            subsystem_vendor_id="1000",
            subsystem_device_id="4000",
        )
        is None
    )
    assert catalog.match_device(vendor="broadcom", model="MegaRAID 9560-16i") is None


def test_no_door_leads_back_to_a_disabled_row(products_path: Path) -> None:
    """反查**没有任何开关**能把停用行放回候选池。

    以前 :meth:`ProductCatalog.find_device_product` 上挂着一个
    ``include_disabled``，只为设备页那一句措辞（区分"停用"与"未登记"）。那句
    解释已按用户 2026-10-15 口径取消，这个参数也连实现一起拆了 —— 留着它
    就是一个能绕过停用的口子，而拆掉之后本条只需确认签名里没这个参数。
    """
    import inspect

    catalog = load_catalog(products_path)

    assert "include_disabled" not in inspect.signature(catalog.find_device_product).parameters
    assert "include_disabled" not in inspect.signature(catalog.match_device).parameters
    # 停用行按型号、按 PCI 都拿不到（上一节钉的是默认路径，这里钉“没有例外入口”）。
    assert catalog.find_device_product(vendor="broadcom", model="9560-16i") is None


def test_dropdown_labels_and_device_types_skip_disabled_rows(products_path: Path) -> None:
    """界面下拉（``labels``）与"本表覆盖哪些类型"（``device_types``）都只看启用的行。

    ``device_types`` 决定按表收窄发现范围：整族都停了还去探一轮该族的厂商工具，
    日志里就只剩"失败原因：退出码 1"那种假故障。
    """
    catalog = load_catalog(products_path)

    assert [item.model for item in catalog.enabled_products] == ["2230-16i"]
    assert [item.model for item in catalog.disabled_products] == ["9560-16i"]
    assert catalog.labels() == ["Linkdata 2230-16i（HBA）"]
    assert catalog.device_types == (catalog.enabled_products[0].type_enum,)
    # 整张表仍然是 2 行：停用不删行（目录与声明要留着，随时可以改回 true）。
    assert len(catalog) == 2


def test_pci_identity_directory_omits_disabled_rows(products_path: Path) -> None:
    """``PciCatalog``（把硬件 PCI 反查成型号那份目录）不含停用行。

    漏了这一层，lspci 只读发现仍会把卡命名成那个已停用的型号，后面按计划刷它的
    固件就成了"停用了却还在动"。
    """
    from firmware_manager.pci_catalog import PciCatalog

    catalog = PciCatalog.from_catalog_file(products_path)

    resolved = catalog.resolve("1000", "10e2", subvendor_id="1000", subdevice_id="4000")
    assert resolved is None or resolved.entry.source != "products"
    # 在册那条照常反查得到，证明不是"整个 products 层都没进来"。
    kept = catalog.resolve("1ff2", "20a2")
    assert kept is not None and kept.entry.model == "2230-16i"


# ====================================================================== #
# 四、设备页：与"未登记"同一堆，不区分措辞
# ====================================================================== #
def test_disabled_card_counts_as_unregistered(products_path: Path) -> None:
    """停用的行落到 ``split_unregistered_rows`` 的"未在册"堆 —— 设备页默认不画它。

    顺带钉住单行判据 :func:`product_of_row`：它只能命中启用的行，**没有**把停用行
    捞回来的开关。一旦哪天有人为了措辞又开一个，"停用"就会在设备页上复活。
    """
    catalog = load_catalog(products_path)

    registered, unregistered = split_unregistered_rows([_hba_row(), _raid_row()], catalog)

    assert [row["model"] for row in registered] == ["2230-16i"]
    assert [row["model"] for row in unregistered] == ["MegaRAID 9560-16i"]
    assert product_of_row(_hba_row(), catalog) is not None
    assert product_of_row(_raid_row(), catalog) is None


# ====================================================================== #
# 五、CLI：点名停用型号也只说"不受支持"，与未登记的键同形
# ====================================================================== #
def test_cli_reports_a_named_disabled_key_exactly_like_an_unknown_one(
    products_path: Path,
) -> None:
    """``--product <停用型号>`` 报错只说"不受支持"，且与从未登记过的键**同形**。

    上一版这里单独开一堆写"已停用（该行写了 enabled: false，要纳入本轮请把它改成
    true）"，等于把停用的型号名单在命令行上又列一遍（用户 2026-10-15 口径：任何
    地方都不该出现，连解释它为什么不在这里也不行）。现在共用一句话 ——
    从报错里反推不出"表里到底哪一行被停了"；下一步动作（改/补 products.yaml
    那一行）不区分两种成因，所以一句"补一行"就够。
    """
    import click

    from firmware_manager.cli.products import resolve_products

    catalog = load_catalog(products_path)
    disabled = catalog.disabled_products[0]

    def _message(key: str) -> str:
        with pytest.raises(click.UsageError) as excinfo:
            resolve_products(catalog, (key,))
        return str(excinfo.value)

    named = _message(disabled.key)
    assert "不受支持" in named
    assert disabled.key in named
    assert "停用" not in named
    # 字段名也不进报错（只钉 ``enabled:`` 这个写法：报错里带的是表的路径，
    # 而临时目录名本身就叫 enabled0，拿"enabled"比会误伤）。
    assert "enabled:" not in named
    # 表内可用项只列启用的那几条：把停用的也列出来等于叫用户去点一个会报错的东西。
    assert catalog.enabled_products[0].key in named
    assert disabled.key not in named.split("表内可用：")[-1]
    # 同一个位置换成一个表里根本没有的键，整句一模一样 —— 这就是"区分不出来"。
    stranger = "acme::never-registered"
    assert _message(stranger).replace(stranger, disabled.key) == named


def test_cli_still_takes_enabled_products(products_path: Path) -> None:
    """正向对照：点名启用的型号照常返回（别让门控把主路径一起挡了）。"""
    from firmware_manager.cli.products import resolve_products

    catalog = load_catalog(products_path)

    taken = resolve_products(catalog, (catalog.enabled_products[0].key,))

    assert [item.model for item in taken] == ["2230-16i"]


# ====================================================================== #
# 六、出厂表：16 行注释迁成字段之后必须仍然干净
# ====================================================================== #
def test_shipped_table_carries_the_disabled_rows_as_data() -> None:
    """出厂 ``config/products.yaml``：37 行全读回来、15 行停用、**零 problem**。

    这一条同时钉住两件事：
    * 迁移没把行弄丢（``#`` 注释是"读不到"，字段是"读得到但不参与"）；
    * 停用之后"每个 Adapter 的工具都在表里声明过"那条不变量仍成立
      （``test_tool_authority`` 读的是整张表，停用不等于删声明）。

    ``C82 PSW 63104`` 已按 PCIe Switch 升级批次启用（2026-12-29）→ 停用 16 → 15、
    启用 21 → 22。
    """
    catalog = load_catalog(Path("config/products.yaml"))

    assert catalog.problems == ()
    assert len(catalog) == 37
    assert len(catalog.disabled_products) == 15
    assert len(catalog.enabled_products) == 22
    # IB 整族仍停用；SWITCH 族只剩 C82 PSW 63104 启用（其余 7 款停用）。
    disabled_types = {item.device_type for item in catalog.disabled_products}
    assert {"ib", "switch"} <= disabled_types


# ====================================================================== #
# 七、界面出口：下拉里没有它，提示语也不提“停用”
# ====================================================================== #
def _window(products_path: Path):
    """起一个只装了配置表的主窗口（不连主机、不读库、不设选择集＝全量视图）。"""
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    window = MainWindow()
    window._catalog = load_catalog(products_path)
    return window


def _config_dir(tmp_path: Path) -> Path:
    """一个临时工作区的 ``config/``（settings.yaml + 夹具 products.yaml）。"""
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / "settings.yaml").write_text("version: 1\n", encoding="utf-8", newline="")
    (directory / "products.yaml").write_text(_PRODUCTS, encoding="utf-8", newline="")
    return directory


def test_the_product_dropdown_offers_only_enabled_rows(tmp_path: Path) -> None:
    """走真实的 :meth:`_reload_catalog`：第 2 步下拉里**压根不出现**停用的型号。

    第三节钉的是 ``enabled_products`` 这份数据，这里钉的是**喂给下拉的那一口**。
    下拉若还留一项，用户勾上它就得到"扫得到那张卡、计划里却没有它"——
    而这不是数据错，是界面给了一个不该给的选项。
    """
    directory = _config_dir(tmp_path)
    window = _window(directory / "products.yaml")
    window.settings_edit.setText(str(directory / "settings.yaml"))
    window.firmware_edit.setText("")
    window._warn = lambda message: None

    window._reload_catalog()

    keys = [key for key, _label in window.products_combo.items()]
    assert keys == ["linkdata::223016i"]
    assert "broadcom::956016i" not in keys


def test_hidden_note_never_mentions_the_disabled_rows(products_path: Path) -> None:
    """藏起来的名单**只说一句“未登记”**，不提其中哪几台是被停的。

    上一轮这里把两堆分成两句话说（“N 台的型号在配置表里已停用（enabled: false）”），
    已按用户 2026-10-15 口径收掉：那等于把停用的型号换个形式又说了一遍。
    代价是明白的：表里确实有那一行时，只说“未登记”会让人去表里找它 —— 字段
    怎么用只写在用户手册里。
    """
    window = _window(products_path)

    window._hide_unregistered([_raid_row(), _unregistered_row()])
    note = window._hidden_unregistered_note()

    assert "另有 2 台设备被默认隐藏" in note
    assert "2 台未登记" in note
    assert "显示未登记设备" in note
    assert "停用" not in note
    assert "enabled" not in note


def test_empty_hint_gives_one_way_back_in(products_path: Path) -> None:
    """空表提示只给**一条**回场路线（补产品行），不提“把字段改回 true”。"""
    window = _window(products_path)

    window._hide_unregistered([_raid_row(), _unregistered_row()])
    hint = window._device_empty_hint("")

    assert "products.yaml" in hint
    assert "补上对应的产品行" in hint
    assert "停用" not in hint
    assert "enabled" not in hint
    # 界面是 QLabel，不是 markdown：星号会原样露出来。
    assert "**" not in hint


def test_loading_the_catalog_logs_nothing_about_disabled_rows(tmp_path: Path) -> None:
    """读一次配置表不得在日志里留下“已停用”那一句（连型号名单一起消失）。

    这一句以前每次启动都打，是 16 个停用型号名字泄到界面上的**最大出口**：
    表格不列它们、下拉不给它们，却把它们整串写进日志，与“任何地方都不出现”直接矛盾。
    """
    directory = _config_dir(tmp_path)
    window = _window(directory / "products.yaml")
    window.settings_edit.setText(str(directory / "settings.yaml"))
    window.firmware_edit.setText("")
    window._warn = lambda message: None
    lines: list[str] = []
    window._log = lambda text: lines.append(str(text))

    window._reload_catalog()

    assert "9560-16i" not in "\n".join(lines)
    assert "停用" not in "\n".join(lines)


# ====================================================================== #
# 八、其余列型号的口：只认启用行（用户 2026-10-15：“也不应该显示”）
# ====================================================================== #
def _dialog_window(tmp_path: Path):
    """把临时工作区的 settings/products 接上真实主窗口（不碰真实仓库与清单）。

    ``firmware_edit`` 指到临时目录（空目录）：既不碰真实固件仓库，又能让
    “仓库存在”这个前置条件成立（查看对话框靠它决定汇总行走哪个分支）。
    """
    directory = _config_dir(tmp_path)
    window = _window(directory / "products.yaml")
    window.settings_edit.setText(str(directory / "settings.yaml"))
    window.firmware_edit.setText(str(tmp_path / "repo"))
    Path(window.firmware_edit.text()).mkdir(exist_ok=True)
    window.inventory_edit.setText(str(tmp_path / "hosts.yaml"))
    window._warn = lambda message: None
    return window


def test_view_products_table_lists_only_enabled_rows(tmp_path: Path, monkeypatch) -> None:
    """「查看产品型号与固件」只画启用行，且**整对话框里没有“停用”二字**。

    历史上有过两版：先"照列 + 标注（已停用）"，后"不列但用汇总行解释个数"——
    两版都把停用的型号（或其个数与字段名）留在了界面上。用户 2026-10-15 的口径是
    连解释也不留：不列的就是不存在的，汇总行的个数与表里一行对一行。
    """
    from PySide6.QtWidgets import QDialog, QLabel, QTableWidget

    window = _dialog_window(tmp_path)
    captured: dict[str, object] = {}

    def _exec(self, *_args, **_kwargs):
        table = self.findChild(QTableWidget)
        captured["rows"] = [table.item(row, 0).text() for row in range(table.rowCount())]
        captured["labels"] = [lab.text() for lab in self.findChildren(QLabel)]
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", _exec)
    # 不要真的把窗口弹上屏（只为了绕开“先画首帧”那一步，不影响填表）。
    window._reveal_dialog_first = lambda dialog: None

    window._wizard_view_products()

    assert captured["rows"] == ["Linkdata 2230-16i（HBA）"]
    text = "\n".join(captured["labels"])  # type: ignore[attr-defined]
    assert "9560-16i" not in text, "停用的型号又以另一种口径漏进了这个对话框"
    assert "停用" not in text
    assert "enabled" not in text
    # 汇总行的个数就是表里那行数（不拿整张表的 37 行去对）。
    assert "配置表 1 个型号" in text


def test_doctor_reports_only_enabled_models(tmp_path: Path) -> None:
    """体检的【产品型号配置表】只逐条列**能刷的那几款**，不补“另有 N 个已停用”。

    体检是拿去对照现场的名单，多一行解释就多一批界面上不该出现的型号信息；
    而「无实现（刷不动）」那条也会被停用行淹掉 —— 本来用来判“要不要新增厂商实现”
    的出口就读不出信号了。
    """
    window = _dialog_window(tmp_path)
    lines: list[str] = []
    window._wizard_log = lambda text: lines.append(str(text))

    window._wizard_doctor()

    body = "\n".join(lines)
    assert "Linkdata 2230-16i" in body
    assert "9560-16i" not in body
    assert "停用" not in body
    assert "enabled" not in body


def test_execution_page_never_names_a_disabled_model(tmp_path: Path) -> None:
    """『任务执行』页的设备→产品命中也不含停用行（本轮自查找出的真漏洞）。

    :meth:`MainWindow._matched_product_for_device` 是 ``find_device_product`` 的一份
    **平行实现**（为了在上百次刷新里不重建 catalog），所以 Core 那一层门控控不到它。
    修之前：一张已停用的卡在执行页会被**命名成那个型号**（还拿它的 display_vendor
    洗厂商名），而计划页、扫描页都说“它不在范围里”。
    """
    from types import SimpleNamespace

    window = _dialog_window(tmp_path)

    products = window._execution_catalog_products()

    assert [item.key for item in products] == ["linkdata::223016i"]
    assert (
        window._matched_product_for_device(
            SimpleNamespace(**_raid_row()), products
        )
        is None
    )
    assert window._product_name_for_device(SimpleNamespace(**_raid_row()), products) == ""
    # 正向对照：在册那张照常命中。
    hit = window._matched_product_for_device(SimpleNamespace(**_hba_row()), products)
    assert hit is not None and hit.model == "2230-16i"


def test_ready_line_counts_against_enabled_rows(tmp_path: Path) -> None:
    """顶部就绪行的分母是**启用行数**。

    分子来自下拉（只给启用行），分母若用 ``len(catalog)``（整张表），出厂表上
    “全选”也只能到 21/37 —— 看起来永远漏选了 16 个，而那 16 个是故意停的。
    """
    window = _dialog_window(tmp_path)
    window._selected_products = ()

    window._refresh_ready_line()

    text = window.ready_label.text()
    assert "0/1 已选" in text
    assert "/2" not in text


def test_upload_firmware_dropdown_hides_disabled_models(tmp_path: Path, monkeypatch) -> None:
    """「导入固件」的型号下拉也不列停用行（用户 2026-10-15 决定：“也一并隐藏”）。

    上一轮这里画的是“仓库维护入口可以看见 + 标注（已停用）”，那是同一个界面上的
    第二种口径（下拉没有它、这里却有它），已按用户决定收掉：要给停用的型号备
    固件，先回 ``config/products.yaml`` 把那一行改回 ``true``。
    """
    from PySide6.QtWidgets import QComboBox, QDialog

    import gui.wizard as wizard_module

    window = _dialog_window(tmp_path)
    image = tmp_path / "2.10.0.6.bin"
    image.write_bytes(b"\x02" * 128)

    class _PickOne:
        """替身文件框：无头环境弹不出原生模态框（拿它等于卡死在子进程里）。"""

        @staticmethod
        def getOpenFileName(*_args, **_kwargs):
            return (str(image), "固件镜像 (*.bin)")

    captured: dict[str, object] = {}

    def _exec(self, *_args, **_kwargs):
        combos = self.findChildren(QComboBox)
        # 产品下拉是“项上挂着型号 key 的那个”——用结构特征找，不靠子控件顺序。
        combo = next(
            item
            for item in combos
            if any(
                item.itemData(i) in {"linkdata::223016i", "broadcom::956016i"}
                for i in range(item.count())
            )
        )
        captured["keys"] = [combo.itemData(i) for i in range(combo.count())]
        captured["texts"] = [combo.itemText(i) for i in range(combo.count())]
        return QDialog.DialogCode.Rejected  # 不真的入库

    monkeypatch.setattr(wizard_module, "QFileDialog", _PickOne)
    monkeypatch.setattr(QDialog, "exec", _exec)

    window._wizard_upload_firmware()

    assert captured["keys"] == ["linkdata::223016i"]
    assert "9560-16i" not in " ".join(captured["texts"])  # type: ignore[attr-defined]


def test_upload_firmware_warns_the_same_whether_empty_or_all_disabled(
    tmp_path: Path,
) -> None:
    """空表和“全行停用”在界面上必须是同一句话：停用的产品连提都不提。

    以前这里会分两种措辞，全停用的那一种会解释“全部写了 enabled: false，把那一行
    改回 true”——按用户 2026-10-15 口径，解释停用本身就是在让停用产品重新出现，所以
    删掉分支：既然对使用者而言后果一样（没有可导的型号），话也该一样。
    """
    window = _dialog_window(tmp_path)
    window._catalog = ProductCatalog(products=(_product(enabled=False),))
    warns: list[str] = []
    window._warn = lambda message: warns.append(str(message))

    window._wizard_upload_firmware()

    assert len(warns) == 1, warns
    assert "没有可用的产品型号" in warns[0]
    assert "config/products.yaml" in warns[0]
    assert "停用" not in warns[0]
    assert "enabled" not in warns[0]


# ====================================================================== #
# 九、固件仓库里还留着包：也不许从仓库这一侧漏回界面
# ====================================================================== #
def _repo_with_two_packages(window, tmp_path: Path) -> None:
    """往窗口指向的仓库里各放一个包：启用型号一个、**停用型号一个**。

    这就是现场最常见的状态：型号在表里被停了，但几百 MB 的镜像没人去 firmware/ 里删
    （也不该删 —— 那是台账与回滚的根据）。上面几节的用例把 ``firmware_edit`` 指到一个
    **空目录**，所以只钉住了“按配置表列型号”的口，没钉住“按磁盘列包”的口 ——
    体检正是后一种：它把 ``repo_report`` 的原始 manifest 清单逐条打出来。
    """
    from firmware_manager.firmware_repo import FirmwareDraft, describe_packages, publish

    root = Path(window.firmware_edit.text())
    payload = (
        # (厂商, 型号, 类型, 落盘目录, 版本) —— 前两行的目录与夹具 products.yaml 一致
        ("Linkdata", "2230-16i", "hba", "hba/Linkdata/2230-16i", "9.9.9"),
        ("broadcom", "9560-16i", "raid", "raid/broadcom/9560-16i", "8.8.8"),
    )
    for index, (vendor, model, device_type, subdir, version) in enumerate(payload):
        binary = tmp_path / f"img{index}.bin"
        binary.write_bytes(b"FW" * (64 + index))
        publish(
            root,
            FirmwareDraft(
                vendor=vendor,
                device_type=device_type,
                model=model,
                version=version,
                bin_path=binary,
                adapter="MockAdapter",
                target_subdir=subdir,
            ),
            # 不传 settings：夹具里那份 settings.yaml 只有 ``version: 1``（供界面读路径），
            # 而 Settings 是 extra=forbid 的 —— 拿它去校验会先撞在校验上，与本题无关。
        )

    # 正向对照（必须）：盘上真躺着两个包，否则下面那些“不出现”全是空跑。
    assert {item.model for item in describe_packages(root)} == {"2230-16i", "9560-16i"}


def test_doctor_does_not_list_the_repository_manifests(tmp_path: Path) -> None:
    """体检不打印仓库原始清单：停用的型号连版本号都不出现，启用的走“按型号”那一段。

    筛掉停用行不够 —— 那句「仓库完整性校验通过（N 个 Manifest）」的 N 是按盘上全部
    文件算的（它说的是“这些文件彼此一致”，与本轮范围无关），筛完会变成“14 个 manifest
    却只列 10 行”，等于用个数差把“这里有东西被藏起来了”写在脸上。所以整段清单不再打：
    型号 + 目录 + 版本由下面的【产品型号配置表】段给（那份天然只含启用行），
    “仓库里有、表里没有”另有「检查固件仓库」这个主动入口。
    """
    window = _dialog_window(tmp_path)
    _repo_with_two_packages(window, tmp_path)
    lines: list[str] = []
    window._wizard_log = lambda text: lines.append(str(text))

    window._wizard_doctor()

    body = "\n".join(lines)
    assert "9560-16i" not in body, "仓库里没删掉的包又把停用的型号带回体检了"
    assert "8.8.8" not in body
    # 启用型号的固件版本照样看得见（走“按型号”那段），说明这不是把固件信息一起删了。
    assert "9.9.9" in body
    # 整段清单不见了（而不只是被筛短）：Adapter 名只有那份原始清单会打。
    assert "MockAdapter" not in body
    assert "停用" not in body and "enabled" not in body


def test_view_products_counts_only_packages_of_enabled_rows(tmp_path: Path, monkeypatch) -> None:
    """「查看产品型号与固件」汇总行的固件包个数同样不含停用行目录下的包。

    这句话就贴在表格下方：写“共 2 个”而表里那一行只对应 1 个，与体检是同一类破绽。
    """
    from PySide6.QtWidgets import QDialog, QLabel, QPushButton

    window = _dialog_window(tmp_path)
    _repo_with_two_packages(window, tmp_path)
    log_lines: list[str] = []
    window._wizard_log = lambda text: log_lines.append(str(text))
    captured: dict[str, object] = {}

    def _exec(self, *_args, **_kwargs):
        captured["labels"] = [lab.text() for lab in self.findChildren(QLabel)]
        # 顺手点一次「检查固件仓库」：它是同一张对话框上另一个按盘说话的出口。
        button = next(
            item for item in self.findChildren(QPushButton) if "检查固件仓库" in item.text()
        )
        button.click()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", _exec)
    window._reveal_dialog_first = lambda dialog: None

    window._wizard_view_products()

    text = "\n".join(captured["labels"])  # type: ignore[attr-defined]
    assert "共 1 个已入库固件包" in text, text
    assert "共 2 个" not in text
    assert "9560-16i" not in text and "停用" not in text and "enabled" not in text
    # 「检查固件仓库」：分母用启用行数（2 个仓库型号对 1 行启用），且不列停用型号名。
    drift = "\n".join(log_lines)
    assert "没有遗漏" in drift
    assert "配置表 1 个" in drift and "配置表 2 个" not in drift
    assert "9560-16i" not in drift


def test_easy_tool_repo_listing_hides_disabled_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """小白向导（``python tools/easy.py doctor``）的仓库清单也不列停用型号的包。

    它是体检的命令行版，读的是同一份 :func:`repo_report`。与 GUI 不同，它**保留**那份
    清单（对小白而言"盘上有哪些包"就是体检的主要内容，而且这里没有第二段可替），
    所以走的是"按目录筛"：**只筛掉**停用行目录下的包，未登记的照列（那不是停用的型号）。
    """
    # 不靠当前工作目录：从测试文件位置反推工程根。
    import importlib.util

    from firmware_manager.firmware_repo import repo_report

    spec = importlib.util.spec_from_file_location(
        "_easy_tool", Path(__file__).resolve().parents[1] / "tools" / "easy.py"
    )
    assert spec is not None and spec.loader is not None
    easy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(easy)

    window = _dialog_window(tmp_path)
    _repo_with_two_packages(window, tmp_path)
    root = Path(window.firmware_edit.text())
    # 连接键本身：仓库包给出的目录就是表里的 ``firmware_dir``。
    assert {item["firmware_dir"] for item in repo_report(root)["packages"]} == {
        "hba/Linkdata/2230-16i",
        "raid/broadcom/9560-16i",
    }

    monkeypatch.setattr(easy, "DEFAULT_SETTINGS", Path(window.settings_edit.text()))
    monkeypatch.setattr(easy, "pause", lambda: None)  # 末尾那句“按回车继续”不能真等

    easy.action_doctor(inventory=tmp_path / "hosts.yaml", firmware=root)

    out = capsys.readouterr().out
    assert "9560-16i" not in out, "仓库清单把停用的型号又从命令行这一侧带回来了"
    assert "8.8.8" not in out
    assert "2230-16i" in out and "9.9.9" in out  # 正向对照：启用型号的包照列
    assert "停用" not in out and "enabled" not in out
