"""PCI **子系统**参与型号归属判定 —— 同 ``vendor:device`` 的两个型号怎么分开。

**要解决的问题**：同一颗芯片会做成 8i / 16i 等多种板卡，PCI 的 ``vendor:device``
**完全相同**（Broadcom 9560-16i 与 9560-8i 都是 ``1000:10e2``）。只按前两段判，
两张卡只能靠 ``products.yaml`` 的**表内顺序**决定归属 —— 排在前面的 16i 会把现场
那张 8i 也一起认领走，计划里写着"刷 9560-16i 固件"，而卡其实是 8i。

**修法**：让配置表能表达子系统。``pci_ids`` 的每一项可以写成
``vvvv:dddd:svvvv[:sdddd]``，判定按**精度择优**（子系统对上 4 分 > 仅
``vendor:device`` 2 分），且**子系统冲突的行直接出局**（"声明了子系统却说不是它"
= 确定不是这张卡）。于是：

* 现场报 ``sub=1000:4010`` → 16i 命中（4 分），8i 出局；
* 现场报 ``sub=1000:4020`` → 16i 出局，8i 命中；
* 现场**没报**子系统 → 两行同为 2 分，回到表内顺序（PCI 粒度的极限，不是配置错）。

本文件钉住这条链路：YAML 解析 → 匹配精度 → ``find_device_product`` 择优 →
``pci_catalog`` 的逐级收窄 → manifest 回填 → GUI 行字段。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from firmware_manager.catalog import (
    ProductCatalog,
    ProductModel,
    _norm_pci,
    _pci_join,
    _pci_parts,
    _pci_specificity,
    backfill_pci_ids,
    load_catalog,
    product_from_manifest,
    save_catalog,
)
from firmware_manager.pci_catalog import PciCatalog, normalize_pci_id

pytestmark = pytest.mark.failure_scenario


def _product(model: str, pci_ids: tuple[str, ...], **overrides) -> ProductModel:
    payload = {
        "model": model,
        "vendor": "broadcom",
        "device_type": "raid",
        "firmware_dir": f"raid/broadcom/{model}",
        "tool": "storcli64",
        "pci_ids": pci_ids,
    }
    payload.update(overrides)
    return ProductModel(**payload)


#: 现场那张 16i 报的子系统（子系统的"厂商"通常就是卡厂商自己）。
SUB_16I = ("1000", "4010")
SUB_8I = ("1000", "4020")


def _probe(catalog: ProductCatalog, *, sub=SUB_16I, only=None, model=None, pci=("1000", "10e2")):
    """按设备侧字段查产品，返回型号名（未命中返回 ``None``）。"""
    found = catalog.find_device_product(
        vendor="Broadcom",
        model=model,
        only=only,
        pci_vendor_id=pci[0],
        pci_device_id=pci[1],
        subsystem_vendor_id=sub[0] if sub else None,
        subsystem_device_id=sub[1] if sub else None,
    )
    return found.model if found is not None else None


# ====================================================================== #
# 一、PCI ID 的解析与归一
# ====================================================================== #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1000:10e2", "1000:10e2"),
        ("1000:10e2:1000:4010", "1000:10e2:1000:4010"),
        ("1000:10e2:1000", "1000:10e2:1000"),
        # 分隔符与 0x 前缀的写法差异都靠 _norm_pci 收口
        ("1000 10e2 1000 4010", "1000:10e2:1000:4010"),
        ("0x1000:0x10e2:0x1000:0x4010", "1000:10e2:1000:4010"),
        ("1000-10e2", "1000:10e2"),
        ("1000.10E2", "1000:10e2"),
    ],
)
def test_pci_id_accepts_subsystem_segments(raw: str, expected: str) -> None:
    """``vvvv:dddd`` 与带子系统的三 / 四段式都要能归一成同一种标准形。"""
    assert _norm_pci(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "1000",  # 只有厂商
        "1000:10e",  # 半截设备号
        "zzzz:10e2",  # 非十六进制
        "1000:10e2:1000:4010:9999",  # 五段（PCI 只有四段）
        "",
        None,
    ],
)
def test_pci_id_rejects_malformed_forms(raw: str | None) -> None:
    """不合法一律返回 ``None``：**不猜、不半截入库**（猜错就把卡认成另一个型号）。"""
    assert _norm_pci(raw) is None


def test_malformed_pci_id_fails_the_row_fast() -> None:
    """一行写坏要**整行拒收并报清楚**，不能静默漏掉一条 ID。"""
    with pytest.raises(ValueError, match="不合法"):
        _product("9560-8i", ("1000:10e2:1000:401",))


def test_pci_parts_splits_into_four_slots() -> None:
    """缺位的子系统归一成 ``None``（而不是空串），下游只需判 ``is None``。"""
    assert _pci_parts("1000:10e2") == ("1000", "10e2", None, None)
    assert _pci_parts("1000:10e2:1000") == ("1000", "10e2", "1000", None)
    assert _pci_parts("1000:10e2:1000:4010") == ("1000", "10e2", "1000", "4010")
    assert _pci_parts("nonsense") is None


def test_pci_join_roundtrips_and_rejects_half_segments() -> None:
    """``_pci_join`` 是回填链路的拼装口：只给 subdevice 时按"未声明"处理。"""
    assert _pci_join("1000", "10E2", "1000", "4010") == "1000:10e2:1000:4010"
    assert _pci_join("1000", "10e2", "1000", None) == "1000:10e2:1000"
    assert _pci_join("1000", "10e2", None, "4010") == "1000:10e2"
    assert _pci_join("1000", "10e", None, None) is None
    assert _pci_join(None, "10e2") is None


@pytest.mark.parametrize(
    ("raw", "score"),
    [
        ("1000:10e2", 2),
        ("1000:10e2:1000", 3),
        ("1000:10e2:1000:4010", 4),
        ("nonsense", 0),
    ],
)
def test_pci_specificity_ranks_declarations(raw: str, score: int) -> None:
    """精度刻度与 :meth:`PciEntry.specificity` 同一套：子系统越全越具体。"""
    assert _pci_specificity(raw) == score


# ====================================================================== #
# 二、匹配精度与"子系统冲突即出局"
# ====================================================================== #
def test_match_level_prefers_the_subsystem_hit() -> None:
    """子系统全对是 4 分；只对 ``vendor:device`` 是 2 分。"""
    product = _product("9560-16i", ("1000:10e2:1000:4010",))
    assert (
        product.pci_match_level(
            pci_vendor_id="1000",
            pci_device_id="10e2",
            subsystem_vendor_id="1000",
            subsystem_device_id="4010",
        )
        == 4
    )
    # 设备没报子系统 → 无区分力，退化到 2 分（仍算命中，只是不再精确）
    assert product.pci_match_level(pci_vendor_id="1000", pci_device_id="10e2") == 2


def test_subsystem_conflict_is_a_definite_miss() -> None:
    """**核心规则**：设备报了子系统而声明里没有它 → 这张卡不是本型号，判 0。

    这条正是"同 ``vendor:device`` 的两个型号能分开"的全部依据。若它退化成"仍然
    命中（只是精度低些）"，表内靠前的 16i 会重新抢走 8i 的设备。
    """
    product = _product("9560-16i", ("1000:10e2:1000:4010",))
    assert (
        product.pci_match_level(
            pci_vendor_id="1000",
            pci_device_id="10e2",
            subsystem_vendor_id="1000",
            subsystem_device_id="4020",
        )
        == 0
    )
    # 子系统厂商本身就不符，同样出局
    assert (
        product.pci_match_level(
            pci_vendor_id="1000",
            pci_device_id="10e2",
            subsystem_vendor_id="14e4",
            subsystem_device_id="4010",
        )
        == 0
    )


def test_vendor_device_mismatch_still_misses() -> None:
    """前两段对不上永远不命中 —— 子系统只是"更细的收窄"，不能反过来放宽。"""
    product = _product("9560-16i", ("1000:10e2:1000:4010",))
    assert product.pci_match_level(pci_vendor_id="1000", pci_device_id="10e0") == 0


def test_matches_pci_stays_backward_compatible() -> None:
    """不传子系统时行为与改动前一致（只比 ``vendor:device``）—— 老调用方不受影响。"""
    product = _product("9560-16i", ("1000:10e2",))
    assert product.matches_pci(pci_vendor_id="1000", pci_device_id="10e2") is True
    assert product.matches_pci(pci_vendor_id="1000", pci_device_id="10e0") is False


# ====================================================================== #
# 三、find_device_product：按精度择优
# ====================================================================== #
def test_two_models_sharing_vendor_device_are_separated_by_subsystem() -> None:
    """两行都写了子系统 → 各认各的卡，与表内顺序无关。"""
    catalog = ProductCatalog(
        products=(
            _product("9560-16i", ("1000:10e2:1000:4010",)),
            _product("9560-8i", ("1000:10e2:1000:4020",)),
        )
    )
    assert _probe(catalog, sub=SUB_16I) == "9560-16i"
    assert _probe(catalog, sub=SUB_8I) == "9560-8i"


def test_subsystem_on_one_row_is_enough_to_separate() -> None:
    """**最低成本的修法**：只给一行补子系统，另一行留两段式兜底，也能分开。

    现场那张 8i 报 ``sub=1000:4020``：16i 因冲突出局，8i 的两段式声明兜住它。
    这是"用户只改一行 YAML 就修好"的那条路径。
    """
    catalog = ProductCatalog(
        products=(
            _product("9560-16i", ("1000:10e2:1000:4010",)),
            _product("9560-8i", ("1000:10e2",)),
        )
    )
    assert _probe(catalog, sub=SUB_16I) == "9560-16i"
    assert _probe(catalog, sub=SUB_8I) == "9560-8i"


def test_device_without_subsystem_falls_back_to_table_order() -> None:
    """设备**没报**子系统时不做冲突判定，回到表内顺序 —— 与改动前完全一致。

    这是 PCI 粒度本身的极限（信息不足），不是配置写错；要突破它只能靠现场能读出
    子系统（``lspci -nn`` / ``storcli64 show all``）。
    """
    catalog = ProductCatalog(
        products=(
            _product("9560-16i", ("1000:10e2:1000:4010",)),
            _product("9560-8i", ("1000:10e2:1000:4020",)),
        )
    )
    assert _probe(catalog, sub=None) == "9560-16i"


def test_legacy_two_segment_rows_keep_the_old_behaviour() -> None:
    """两行都没写子系统 → 行为与改动前逐字一致（表内靠前者胜出）。"""
    catalog = ProductCatalog(
        products=(
            _product("9560-16i", ("1000:10e2",)),
            _product("9560-8i", ("1000:10e2",)),
        )
    )
    assert _probe(catalog, sub=SUB_8I) == "9560-16i"
    assert _probe(catalog, sub=None) == "9560-16i"


def test_unknown_subsystem_matches_neither_row() -> None:
    """报了个谁都没声明的子系统 → 两行都出局，返回 ``None``（**不猜**）。

    比"随便挑一行"安全得多：猜错就是刷错固件。返回 ``None`` 时界面会把该设备
    判成"不属于所选产品"，用户看得见这个矛盾。
    """
    catalog = ProductCatalog(
        products=(
            _product("9560-16i", ("1000:10e2:1000:4010",)),
            _product("9560-8i", ("1000:10e2:1000:4020",)),
        )
    )
    assert _probe(catalog, sub=("1000", "9999")) is None


def test_selection_scope_still_narrows_by_subsystem() -> None:
    """``only`` 收窄与子系统判定叠加：选了 16i 而现场是 8i → **不认领**（返回 None）。

    改动前这里是"PCI 命中即 return" → 会把 8i 的设备标成 16i，计划里就写"刷 16i"。
    现在它出局，界面按"不属于所选产品"处理 —— 宁可让用户看见矛盾，也不静默错刷。
    """
    catalog = ProductCatalog(
        products=(
            _product("9560-16i", ("1000:10e2:1000:4010",)),
            _product("9560-8i", ("1000:10e2:1000:4020",)),
        )
    )
    assert _probe(catalog, sub=SUB_8I, only=("broadcom::956016i",)) is None
    assert _probe(catalog, sub=SUB_16I, only=("broadcom::956016i",)) == "9560-16i"


def test_model_string_still_rescues_when_pci_ids_are_absent() -> None:
    """没有 PCI ID 时仍走型号字符串（含 OEM 前缀），这条路不能被子系统改动带坏。"""
    catalog = ProductCatalog(
        products=(
            _product("9560-16i", ()),
            _product("9560-8i", ()),
        )
    )
    assert _probe(catalog, sub=None, model="MegaRAID 9560-8i") == "9560-8i"


# ====================================================================== #
# 四、pci_catalog（lspci 只读发现那一侧）
# ====================================================================== #
def test_pci_catalog_carries_subsystem_from_the_catalog_file(tmp_path: Path) -> None:
    """``products.yaml`` 的四段式要变成 ``PciEntry`` 的 subvendor/subdevice。

    否则 lspci 只读发现的设备仍然只能按前两段定名，同 ID 的两个型号还是分不开。
    """
    path = tmp_path / "products.yaml"
    save_catalog(
        path,
        [
            _product("9560-16i", ("1000:10e2:1000:4010",)),
            _product("9560-8i", ("1000:10e2:1000:4020",)),
        ],
    )
    catalog = PciCatalog.from_catalog_file(path)
    by_model = {entry.model: entry for entry in catalog.entries}
    assert by_model["9560-16i"].subvendor_id == "1000"
    assert by_model["9560-16i"].subdevice_id == "4010"
    assert by_model["9560-8i"].subdevice_id == "4020"

    # 逐级收窄：子系统全对时给到精确型号
    match = catalog.resolve("1000", "10e2", subvendor_id="1000", subdevice_id="4020")
    assert match is not None
    assert match.entry.model == "9560-8i"
    assert match.level == "vendor+device+subsystem"


def test_pci_catalog_ignores_malformed_rows_instead_of_failing(tmp_path: Path) -> None:
    """表里混进坏 ID 时只跳过它，不让整张目录失效（这张表只是"把名字显示对"的增强）。"""
    path = tmp_path / "products.yaml"
    path.write_text(
        "version: 1\nproducts:\n"
        "- model: 9560-8i\n  vendor: broadcom\n  device_type: raid\n"
        "  firmware_dir: raid/broadcom/9560-8i\n  tool: storcli64\n"
        "  pci_ids: ['1000:10e2:1000:4020']\n"
        "- model: broken\n  vendor: x\n  device_type: raid\n  firmware_dir: raid/x\n"
        "  pci_ids: ['nonsense']\n",
        encoding="utf-8",
        newline="",
    )
    catalog = PciCatalog.from_catalog_file(path)
    assert [entry.model for entry in catalog.entries] == ["9560-8i"]


def test_normalize_pci_id_is_unchanged() -> None:
    """``pci_catalog.normalize_pci_id`` 仍按"单段 4 位"工作（子系统由 _split_pci_id 拆）。"""
    assert normalize_pci_id("0xE6") == "00e6"
    assert normalize_pci_id("1000") == "1000"


# ====================================================================== #
# 五、manifest → 配置表 的回填
# ====================================================================== #
def _fake_manifest(
    root: Path,
    rel_dir: str,
    pci: list[dict],
    *,
    models: list[str] | None = None,
) -> SimpleNamespace:
    """造一个最小 manifest（``product_from_manifest`` 只读这几个字段）。

    ``device_type`` 特意用带 ``.value`` 的对象：真实 manifest 里它是枚举，
    而 ``product_from_manifest`` 走的正是 ``getattr(..., "value", "")`` 那条路。
    """
    source = root / rel_dir / "7.20" / "manifest.yaml"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("manifest_version: 1\n", encoding="utf-8", newline="")
    return SimpleNamespace(
        source_path=str(source),
        vendor="broadcom",
        device_type=SimpleNamespace(value="raid"),
        identity=SimpleNamespace(
            pci=[SimpleNamespace(**item) for item in pci],
            models=list(models or []),
        ),
    )


def test_product_from_manifest_keeps_the_subsystem(tmp_path: Path) -> None:
    """从固件包反推一行产品时，``identity.pci`` 的子系统不能丢。

    丢了等于把固件包里已经写好的区分信息浪费掉，回填出来的表还是分不开 8i/16i。
    """
    manifest = _fake_manifest(
        tmp_path,
        "raid/broadcom/9560-16i",
        [{"vendor": "1000", "device": "10e2", "subvendor": "1000", "subdevice": "4010"}],
        models=["9560-16i"],
    )
    product = product_from_manifest(manifest, root=tmp_path)
    assert product.pci_ids == ("1000:10e2:1000:4010",)


def test_backfill_upgrades_a_weaker_declaration(tmp_path: Path) -> None:
    """回填要把表里那条**两段式**换成 manifest 声明的四段式，而不是并排追加。

    并排留着两段式的后果：它是"兜底声明"，会在子系统冲突时仍然命中，把本该判给
    8i 的卡重新抢回 16i —— 修好的区分能力又被打回原形。
    """
    path = tmp_path / "products.yaml"
    save_catalog(
        path,
        [
            _product("9560-16i", ("1000:10e2",)),
            _product("9560-8i", ("1000:10e2",)),
        ],
    )
    manifests = (
        _fake_manifest(
            tmp_path,
            "raid/broadcom/9560-16i",
            [{"vendor": "1000", "device": "10e2", "subvendor": "1000", "subdevice": "4010"}],
        ),
    )
    updated = backfill_pci_ids(path, tmp_path, manifests=manifests)
    assert updated == ("broadcom 9560-16i（RAID）",)

    reloaded = load_catalog(path)
    by_model = {item.model: item.pci_ids for item in reloaded.products}
    assert by_model["9560-16i"] == ("1000:10e2:1000:4010",)  # 被升级
    assert by_model["9560-8i"] == ("1000:10e2",)  # 未声明的行不动


def test_backfill_does_not_downgrade_a_hand_written_subsystem(tmp_path: Path) -> None:
    """表里手填的子系统**优先于** manifest 的弱声明：同级或更精确时保持不动。

    "只追加不清空"的保守口径要保住 —— 现场手填的值是他们核对过的，
    被一份没有子系统的 manifest 抹掉就白填了。
    """
    path = tmp_path / "products.yaml"
    save_catalog(path, [_product("9560-8i", ("1000:10e2:1000:4020",))])
    manifests = (
        _fake_manifest(
            tmp_path,
            "raid/broadcom/9560-8i",
            [{"vendor": "1000", "device": "10e2", "subvendor": None, "subdevice": None}],
        ),
    )
    assert backfill_pci_ids(path, tmp_path, manifests=manifests) == ()
    reloaded = load_catalog(path)
    assert reloaded.products[0].pci_ids == ("1000:10e2:1000:4020",)


def test_backfill_is_idempotent(tmp_path: Path) -> None:
    """跑第二遍不该再写盘（否则每次开界面都多一个 .bak）。"""
    path = tmp_path / "products.yaml"
    save_catalog(path, [_product("9560-16i", ("1000:10e2",))])
    manifests = (
        _fake_manifest(
            tmp_path,
            "raid/broadcom/9560-16i",
            [{"vendor": "1000", "device": "10e2", "subvendor": "1000", "subdevice": "4010"}],
        ),
    )
    assert backfill_pci_ids(path, tmp_path, manifests=manifests) != ()
    assert backfill_pci_ids(path, tmp_path, manifests=manifests) == ()


# ====================================================================== #
# 六、落盘往返与出厂表回归
# ====================================================================== #
def test_subsystem_survives_a_save_load_roundtrip(tmp_path: Path) -> None:
    """四段式要原样写回 YAML 再读回来 —— 否则"改了不生效"会变成常态。"""
    path = tmp_path / "products.yaml"
    save_catalog(path, [_product("9560-16i", ("1000:10e2:1000:4010",))])
    assert "1000:10e2:1000:4010" in path.read_text(encoding="utf-8")
    assert load_catalog(path).products[0].pci_ids == ("1000:10e2:1000:4010",)


def test_shipped_catalog_still_loads_clean() -> None:
    """出厂表必须仍然干净加载（本改动只放宽了 ``pci_ids`` 的形态，不该动别的）。"""
    catalog = load_catalog(Path("config/products.yaml"))
    assert catalog.problems == ()
    assert len(catalog) == 37
