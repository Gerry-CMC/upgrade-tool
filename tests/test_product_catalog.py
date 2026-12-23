"""产品型号配置表（§10.1 / §11.3 的界面侧落地）—— `config/products.yaml`。

这张表是 V1.2 新增的"已知产品型号"唯一来源，同时承担三件事：

1. 界面上「选择产品型号」多选下拉的选项来源；
2. 「导入固件镜像」的**落盘路径**（``firmware_dir``，相对固件仓库根）；
3. 扫描 / 生成计划 / 升级的**范围收窄依据**（只处理选中的产品）。

三条都属于"错了会静默出事故"的类型（固件落到别的目录、扫描结果为空、
刷了不该刷的卡），故单独成文件钉住。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from firmware_manager.catalog import (
    CATALOG_VERSION,
    ProductCatalog,
    ProductModel,
    load_catalog,
    normalize_upgrade_command,
    save_catalog,
    seed_from_repository,
    versions_of,
)

pytestmark = pytest.mark.failure_scenario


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


# ---------------------------------------------------------------------- #
# Schema 与安全
# ---------------------------------------------------------------------- #
def test_firmware_dir_must_stay_inside_the_repository() -> None:
    """``firmware_dir`` 是"上传即落盘"的落点，必须禁止绝对路径与 ``..`` 上跳。

    否则"导入固件镜像"就变成一个任意写入口 —— 用户以为只是把 .bin 放进仓库。
    """
    for bad in ("../outside", "/etc/passwd", "raid/../../x", "C:/Windows", ""):
        with pytest.raises(ValueError):
            _product(firmware_dir=bad)


def test_device_type_must_be_known() -> None:
    """设备类型拼错会让扫描收窄到不存在的类型，症状是"一台都扫不到"。"""
    with pytest.raises(ValueError):
        _product(device_type="graphics")


def test_catalog_roundtrip_keeps_products_and_backs_up(tmp_path: Path) -> None:
    path = tmp_path / "products.yaml"
    catalog = ProductCatalog(products=(_product(),))
    save_catalog(path, catalog)
    first = load_catalog(path)

    assert len(first) == 1
    assert first.products[0].model == "3260-10i"
    assert first.products[0].firmware_dir == "raid/Linkdata/3260-10i"

    save_catalog(path, ProductCatalog(products=(_product(model="9560-16i"),)))
    assert (tmp_path / "products.yaml.bak").is_file()


def test_save_catalog_keeps_device_type_separators(tmp_path: Path) -> None:
    """自动重写（PCI 回填走 ``save_catalog``）必须保留设备类型分隔线注释。

    表是按 device_type 分组人工维护的；若重写时洗成一大块无注释文本，
    下次手工加型号的插入点就找不到了（插错组还会打乱"表内靠前先胜"）。
    分组必须是**稳定**的：组内相对顺序不可变（同分判定的依据）。
    """
    path = tmp_path / "products.yaml"
    save_catalog(
        path,
        [
            _product(),
            _product(
                model="9500-8i",
                vendor="broadcom",
                device_type="hba",
                firmware_dir="hba/broadcom/9500-8i",
                tool="storcli64",
            ),
            _product(model="3260-18i"),
        ],
    )

    text = path.read_text(encoding="utf-8")
    assert text.count("▼") == 2  # RAID 一组、HBA 一组
    # raid 组内部保持传入顺序：3260-10i 仍在 3260-18i 之前。
    assert text.index("3260-10i") < text.index("3260-18i")
    # 读回 → 再落盘必须幂等（分隔线与行序都不再变）。
    save_catalog(path, load_catalog(path))
    assert path.read_text(encoding="utf-8") == text


def test_shipped_catalog_is_grouped_by_device_type() -> None:
    """随包发布的那份表必须按 device_type 连续分块（同类型行不交错）。

    分隔线的可读性建立在"块连续"上；交错会让 ``save_catalog`` 的稳定分组
    改变行序，动摇 PCI 同分判定。
    """
    catalog = load_catalog(Path(__file__).resolve().parents[1] / "config" / "products.yaml")

    kinds = [item.device_type for item in catalog]
    seen_order = list(dict.fromkeys(kinds))
    grouped = sorted(kinds, key=seen_order.index)
    assert kinds == grouped


def test_missing_catalog_is_empty_not_an_error(tmp_path: Path) -> None:
    """文件不存在返回空表：首次启动本来就是空的（随后从固件仓库播种）。"""
    catalog = load_catalog(tmp_path / "nope.yaml")

    assert len(catalog) == 0
    assert catalog.problems == ()


def test_one_broken_row_does_not_invalidate_the_whole_table(tmp_path: Path) -> None:
    """单行写坏只跳过该行并记问题 —— 让整张表失效等于把用户锁在门外。"""
    path = tmp_path / "products.yaml"
    path.write_text(
        f"version: {CATALOG_VERSION}\n"
        "products:\n"
        "  - model: good\n"
        "    vendor: acme\n"
        "    device_type: raid\n"
        "    firmware_dir: raid/acme/good\n"
        "  - model: bad\n"
        "    vendor: acme\n"
        "    device_type: raid\n"
        "    firmware_dir: ../escape\n"
        "  - model: good\n"
        "    vendor: acme\n"
        "    device_type: raid\n"
        "    firmware_dir: raid/acme/good\n",
        encoding="utf-8",
    )

    catalog = load_catalog(path)

    assert [item.model for item in catalog] == ["good"]
    assert len(catalog.problems) == 2
    assert any("重复" in text for text in catalog.problems)


def test_catalog_keys_are_stable_under_formatting_noise() -> None:
    """比较键必须归一化（大小写 / 连字符 / 空格），否则"选了卡却扫不到"。"""
    assert _product().key == _product(model="3260 10i").key
    assert _product(vendor="LINKDATA").key == _product().key


# ---------------------------------------------------------------------- #
# display_vendor：客户可见厂商展示名（只洗显示，不动身份 / 落盘）
# ---------------------------------------------------------------------- #
def test_display_vendor_masks_vendor_in_label_but_not_identity() -> None:
    """设了 ``display_vendor`` → label 用中性名，但 ``vendor`` / ``key`` 仍是真实厂商。

    这正是该字段存在的全部理由：个别厂商名不便对客户展示，而身份键
    ``key``、扫描厂商收窄、落盘都依赖真实 ``vendor`` —— 所以只能洗显示、不能改真值。
    """
    product = _product(vendor="Sugon", display_vendor="通用")

    assert product.vendor == "Sugon"  # 内部真名不变
    assert product.key == "sugon::326010i"  # 身份键按真名算，不受 display 影响
    assert product.vendor_display == "通用"
    assert product.label == "通用 3260-10i（RAID）"


def test_absent_display_vendor_shows_real_vendor() -> None:
    """**没写** ``display_vendor``（缺失=None）→ 展示名与目录都是真实值（既有行为零变化）。"""
    product = _product()

    assert product.display_vendor is None
    assert product.vendor_display == product.vendor
    assert product.firmware_dir_display == product.firmware_dir
    assert product.label == "Linkdata 3260-10i（RAID）"


def test_blank_display_vendor_hides_vendor_in_label_and_dir() -> None:
    """**写了但留空**（``""``）→ 客户侧不显示厂商名：label 无厂商、路径厂商段变占位符。

    ``""`` 与缺失的 ``None`` 必须区分：前者是"故意对客户隐藏"，后者是"照常显示真名"。
    """
    product = _product(vendor="Sugon", display_vendor="", firmware_dir="raid/Sugon/3260-10i")

    assert product.display_vendor == ""  # 与 None 区分开
    assert product.vendor == "Sugon"  # 真实厂商仍在
    assert product.key == "sugon::326010i"  # 身份不受影响
    assert product.vendor_display == ""  # 隐藏
    assert product.label == "3260-10i（RAID）"  # 无前导空格
    assert product.firmware_dir == "raid/Sugon/3260-10i"  # 真实路径不变
    assert product.firmware_dir_display == "raid/—/3260-10i"  # 路径厂商段被洗成占位符


def test_firmware_dir_display_swaps_only_the_vendor_segment() -> None:
    """展示目录只换路径里等于厂商名的那段，真 ``firmware_dir`` 不受影响。"""
    product = _product(
        vendor="Sugon", display_vendor="通用", device_type="ib", firmware_dir="ib/Sugon/400GS1"
    )

    assert product.firmware_dir == "ib/Sugon/400GS1"  # 真实路径不变（上传/匹配用它）
    assert product.firmware_dir_display == "ib/通用/400GS1"
    # 路径里没有厂商段时不猜、原样返回。
    stray = _product(vendor="Sugon", display_vendor="通用", firmware_dir="raid/Other/3260-10i")
    assert stray.firmware_dir_display == "raid/Other/3260-10i"


def test_display_vendor_written_back_only_when_present(tmp_path: Path) -> None:
    """``display_vendor`` 三态落盘：缺失不写（既有行字节不变）；留空也写（隐藏意图不能丢）。"""
    path = tmp_path / "products.yaml"
    save_catalog(path, ProductCatalog(products=(_product(), _product(vendor="Mellanox"))))
    # 缺失（None）：不写字段。只判缩进的**字段行**（行首两空格 + 冒号），避开表头注释里的同名文案。
    assert "\n  display_vendor:" not in path.read_text(encoding="utf-8")

    path2 = tmp_path / "with.yaml"
    save_catalog(path2, ProductCatalog(products=(_product(display_vendor="通用"),)))
    text = path2.read_text(encoding="utf-8")
    assert "display_vendor: 通用" in text
    assert "vendor: Linkdata" in text  # 真实厂商仍在
    save_catalog(path2, load_catalog(path2))
    assert path2.read_text(encoding="utf-8") == text  # 读回 → 再落盘幂等

    # 写了但留空（""）：必须落盘成 ``display_vendor: ''``，且读回仍是 "" 而不是缺失（None）。
    path3 = tmp_path / "hide.yaml"
    save_catalog(path3, ProductCatalog(products=(_product(display_vendor=""),)))
    hide_text = path3.read_text(encoding="utf-8")
    assert "display_vendor: ''" in hide_text
    assert load_catalog(path3).products[0].display_vendor == ""
    save_catalog(path3, load_catalog(path3))
    assert path3.read_text(encoding="utf-8") == hide_text


# ---------------------------------------------------------------------- #
# 升级命令（``upgrade_command``）：厂商简写 → 模板，以及"什么命令不许入库"
# ---------------------------------------------------------------------- #
def test_upgrade_command_normalizes_the_vendor_shorthand() -> None:
    """厂商文档里的 ``/cx`` + ``xx.bin`` 要能原样搬进表里，由工具补成占位符。

    这是这个字段存在的全部理由：厂商给的就是一行 ``ps3cli /cx download file=xx.bin``，
    要人工改成 ``{c_index}`` / ``{remote_fw}`` 一定会漏、会改错一个字母。
    """
    assert (
        _product(upgrade_command="ps3cli /cx download file=xx.bin ResetNow").upgrade_command
        == "ps3cli /c{c_index} download file={remote_fw} ResetNow"
    )
    # 各家 CLI 把"控制器 c / 端口 p / 交换机 psw"都写成 /前缀+x —— 统一代入同一个序号。
    assert (
        _product(
            device_type="nic", tool="sxecli", upgrade_command="sxecli /px upgrade file=xx.bin"
        ).upgrade_command
        == "sxecli /p{c_index} upgrade file={remote_fw}"
    )
    assert (
        _product(upgrade_command="ps3cli /pswx download file=xx.bin fwtype=4").upgrade_command
        == "ps3cli /psw{c_index} download file={remote_fw} fwtype=4"
    )
    # 双空格（厂商表里极常见）折叠，且已经是占位符写法的输入原样通过（幂等）。
    already = "ps3cli /c{c_index} download file={remote_fw} ResetNow"
    assert _product(upgrade_command=already).upgrade_command == already
    assert (
        _product(
            device_type="ib",
            tool="shcacli",
            upgrade_command="shcacli upgrade -d shca_x -i  xx.bin b -f",
        ).upgrade_command
        == "shcacli upgrade -d shca_x -i {remote_fw} b -f"
    )


def test_upgrade_command_is_normalized_on_save_and_load(tmp_path: Path) -> None:
    """落盘 → 读回必须幂等：``save_catalog`` 重写本文件时不得把模板再改一遍。"""
    path = tmp_path / "products.yaml"
    save_catalog(
        path, ProductCatalog(products=(_product(upgrade_command="ps3cli /cx show file=xx.bin"),))
    )

    assert "file={remote_fw}" in path.read_text(encoding="utf-8")
    first = load_catalog(path)
    second = load_catalog(path)
    assert first.products[0].upgrade_command == "ps3cli /c{c_index} show file={remote_fw}"
    assert first.problems == () and second.problems == ()


@pytest.mark.parametrize(
    "raw",
    [
        # shell 元字符：产品表的编辑门槛远低于代码评审，放开一个 ``;`` 就等于
        # "改 YAML 即可在目标机执行任意命令"（§9 D1 禁止 manifest 携带命令的理由全在这）。
        "ps3cli /cx download file=xx.bin; rm -rf /",
        "ps3cli /cx download file=xx.bin && reboot",
        "ps3cli /cx download file=$(evil).bin",
        # 未知占位符：填不满，``.format()`` 会在刷写那一刻 KeyError。
        "ps3cli /c{ctrl} download file={remote_fw}",
        # 没有 {remote_fw}：不知道该刷哪个文件的命令不能执行。
        "ps3cli /cx show all",
        # 带路径的可执行名：绕开"目标机上已分发的工具"这套定位口径。
        "/opt/tools/ps3cli /cx download file=xx.bin",
    ],
)
def test_upgrade_command_rejects_dangerous_or_unusable_forms(raw: str) -> None:
    with pytest.raises(ValueError):
        _product(upgrade_command=raw)


def test_blank_command_means_use_the_builtin_template() -> None:
    """空 / 纯空白的 ``upgrade_command`` = "不覆盖"，而不是一个错行。

    YAML 里写成 ``upgrade_command:``（空值）是"删掉命令"的自然写法，
    当成坏行跳过会把整个型号行一并丢（连 ``pci_ids`` 都没了）—— 过度反应。
    """
    for blank in ("", "   ", "\t"):
        assert _product(upgrade_command=blank).upgrade_command == ""


def test_upgrade_command_program_must_match_the_tool_column() -> None:
    """命令里的可执行名与本行 ``tool`` 不一致 → 整行拒收。

    两者必有一处是笔误（``ps3icl`` 打错、或把别家卡的命令扫过来）。放过去的症状是
    "固件已上传、设备锁已拿到、正处在刷写窗口里"才报 command not found。
    """
    with pytest.raises(ValueError, match="不一致"):
        _product(tool="ps3cli", upgrade_command="storcli64 /cx download file=xx.bin ResetNow")


def test_broken_command_skips_only_its_own_row(tmp_path: Path) -> None:
    """命令写坏只跳那一行，并说清原因 —— 其余型号照常可用。"""
    path = tmp_path / "products.yaml"
    path.write_text(
        f"version: {CATALOG_VERSION}\n"
        "products:\n"
        "  - model: ok\n"
        "    vendor: acme\n"
        "    device_type: raid\n"
        "    firmware_dir: raid/acme/ok\n"
        "    tool: ps3cli\n"
        "    upgrade_command: ps3cli /cx download file=xx.bin; reboot\n"
        "  - model: fine\n"
        "    vendor: acme\n"
        "    device_type: raid\n"
        "    firmware_dir: raid/acme/fine\n",
        encoding="utf-8",
    )

    catalog = load_catalog(path)

    assert [item.model for item in catalog] == ["fine"]
    assert len(catalog.problems) == 1
    assert "元字符" in catalog.problems[0], catalog.problems


def test_shipped_catalog_loads_clean_and_uses_the_bare_program() -> None:
    """随包发布的 ``config/products.yaml`` 必须**零问题**加载。

    这张表是人工编辑的，坏一行就少一个型号（而界面上只表现为"下拉里没有它"）；
    把整张表钉在门禁里，比现场发现"扫不到卡"再回头查一天便宜得多。
    """
    catalog = load_catalog(Path(__file__).resolve().parents[1] / "config" / "products.yaml")

    assert catalog.problems == ()
    assert len(catalog) > 0
    for item in catalog:
        if not item.upgrade_command:
            continue
        # 表里存的必须是**已归一**的写法（``save_catalog`` 重写时才不会二次改写）。
        assert "xx.bin" not in item.upgrade_command, item
        assert "{remote_fw}" in item.upgrade_command, item
        assert item.upgrade_command == normalize_upgrade_command(item.upgrade_command), item
        if item.tool:
            assert item.upgrade_command.split()[0] == item.tool, item


# ---------------------------------------------------------------------- #
# 设备匹配（扫描与计划的范围收窄点）
# ---------------------------------------------------------------------- #
def test_matches_tolerates_vendor_prefixes_in_reported_model() -> None:
    """目标机读回的型号常带前后缀，严格相等会让用户"明明选了这张卡却扫不到"。"""
    product = _product(model="9560-16i", vendor="broadcom")

    assert product.matches(vendor="broadcom", model="9560-16i")
    assert product.matches(vendor="LSI", model="LSI MegaRAID 9560-16i")
    assert product.matches(vendor=None, model="9560-16i(2G)")
    assert not product.matches(vendor="broadcom", model="9400-8i")
    assert not product.matches(vendor="broadcom", model="")


def test_find_device_product_respects_the_selection() -> None:
    """``only`` 参数是"只处理选中产品"的落点：不在选择集里的产品一律不返回。"""
    catalog = ProductCatalog(
        products=(
            _product(model="3260-10i", vendor="Linkdata"),
            _product(model="9560-16i", vendor="broadcom", firmware_dir="raid/broadcom/9560-16i"),
        )
    )
    first = catalog.products[0]

    assert (
        catalog.find_device_product(vendor="broadcom", model="9560-16i", only=(first.key,)) is None
    )
    hit = catalog.find_device_product(vendor="Linkdata", model="3260-10i", only=(first.key,))
    assert hit is not None and hit.model == "3260-10i"


# ---------------------------------------------------------------------- #
# 版本枚举（第 2 步的版本下拉）
# ---------------------------------------------------------------------- #
def test_versions_of_sorts_semantically_not_as_strings(tmp_path: Path) -> None:
    """版本必须按 §2.3 的语义序排 —— 字典序会把 ``9.50`` 排在 ``10.0`` 前面，
    而用户默认选"第一个"，等于选错版本。"""
    product = _product(firmware_dir="raid/acme/x")
    base = tmp_path / "raid" / "acme" / "x"
    for version in ("9.50", "10.0", "2.10.0.6"):
        (base / version).mkdir(parents=True)
        (base / version / "manifest.yaml").write_text("manifest_version: 1\n", encoding="utf-8")
    # 没有 manifest 的目录不算"已入库"
    (base / "99.9").mkdir()

    assert versions_of(tmp_path, product) == ("10.0", "9.50", "2.10.0.6")


def test_versions_of_returns_empty_for_unknown_dir(tmp_path: Path) -> None:
    assert versions_of(tmp_path, _product()) == ()


def test_versions_of_parsable_descending_unparsable_last(tmp_path: Path) -> None:
    """回归：可解析版本必须按语义**降序**在前，不可解析的稳定排在最后。

    历史缺陷：``versions_of`` 用 ``sorted(..., reverse=True)`` 包着一个
    "升序时可解析排前"的比较器，反转后把不可解析的目录顶到第一个 —— 而界面用
    ``versions[0]`` 当默认最新版，等于默认选中一个根本没法比较的目录。
    """
    product = _product(firmware_dir="raid/acme/order")
    base = tmp_path / "raid" / "acme" / "order"
    for version in ("7.9", "10.0", "bad@@", "2.5", "V18"):
        (base / version).mkdir(parents=True)
        (base / version / "manifest.yaml").write_text("manifest_version: 1\n", encoding="utf-8")

    result = versions_of(tmp_path, product)

    # 可解析的语义降序在前（``V18`` 是合法版本串：§2.3 规定数字段 < 字母段，故 V18 最大）。
    assert result == ("V18", "10.0", "7.9", "2.5", "bad@@")
    # 不可解析的 ``bad@@`` 稳居最后，且不被丢弃。
    assert result[-1] == "bad@@"
    assert result.index("bad@@") == len(result) - 1


def test_versions_of_real_shape_cpld_v18_beats_firmware(tmp_path: Path) -> None:
    """真实形态：同一目录下同时有固件版本 ``2.10.0.7`` 与 CPLD 版本 ``V18``。

    ``V18`` 是**可解析**版本（:func:`parse_version` 保留字母段，§2.3 规定数字段 < 字母段），
    因此它按 §2.3 的语义本就"更高"、排在 ``2.10.0.7`` 前面 —— 这不是
    "不可解析排最前"那个缺陷（那只影响 ``bad@@`` 这类无法解析的目录）。
    本用例把这条**语义边界**钉住：修 ``reverse=True`` 既不会、也不该改变它。
    """
    product = _product(firmware_dir="raid/acme/real")
    base = tmp_path / "raid" / "acme" / "real"
    for version in ("2.10.0.7", "V18"):
        (base / version).mkdir(parents=True)
        (base / version / "manifest.yaml").write_text("manifest_version: 1\n", encoding="utf-8")

    from firmware_manager.versioning import is_parsable_version, version_compare

    assert is_parsable_version("V18") and is_parsable_version("2.10.0.7")
    assert version_compare("V18", "2.10.0.7").order == 1
    assert versions_of(tmp_path, product) == ("V18", "2.10.0.7")


# ---------------------------------------------------------------------- #
# 与固件仓库联动
# ---------------------------------------------------------------------- #
def test_seed_from_repository_builds_one_row_per_model(
    firmware_repo_root: Path, settings_path: Path
) -> None:
    """播种是"新装工具第一次打开"的关键路径：不能空着让用户自己去填。"""
    from firmware_manager.config import load_settings

    catalog = seed_from_repository(firmware_repo_root, settings=load_settings(settings_path))

    # conftest 的仓库没有 identity.models（只有 PCI 身份），故没有型号可播种 ——
    # 这正是"宁可不播种，也不猜一个型号"的正确行为。
    assert len(catalog) == 0


def test_publish_honours_the_catalog_directory(tmp_path: Path, settings_path: Path) -> None:
    """「导入固件镜像」必须落到配置表写好的目录，而不是按厂商名重新推一遍。"""
    from firmware_manager.config import load_settings
    from firmware_manager.firmware_repo import FirmwareDraft, publish

    root = tmp_path / "repo"
    root.mkdir()
    # 先放一个合法仓库：publish 末尾会刷新索引 + 体检，空仓库会被拒绝
    _seed_repo(root, settings_path)

    binary = tmp_path / "Image_2.10.0.6_RAID-Linkdata_3260-10i.bin"
    binary.write_bytes(b"FAKE-FIRMWARE" * 10)

    result = publish(
        root,
        FirmwareDraft(
            vendor="Linkdata",
            device_type="raid",
            model="3260-10i",
            version="2.10.0.6",
            bin_path=binary,
            adapter="MockAdapter",
            target_subdir="raid/Linkdata/3260-10i",
        ),
        settings=load_settings(settings_path),
    )

    assert result.firmware_path.parent == root / "raid" / "Linkdata" / "3260-10i" / "2.10.0.6"
    assert result.firmware_path.is_file()

    # 同名上传 = 覆盖（需求："当同名的固件上传时，覆盖"）
    binary.write_bytes(b"NEWER-CONTENT" * 10)
    again = publish(
        root,
        FirmwareDraft(
            vendor="Linkdata",
            device_type="raid",
            model="3260-10i",
            version="2.10.0.6",
            bin_path=binary,
            adapter="MockAdapter",
            target_subdir="raid/Linkdata/3260-10i",
        ),
        settings=load_settings(settings_path),
    )
    assert again.firmware_path.read_bytes() == binary.read_bytes()


def test_publish_rejects_a_directory_outside_the_repository(
    tmp_path: Path, settings_path: Path
) -> None:
    """落盘目录越出仓库根一律拒绝（上传是外部输入，不能变成任意写）。"""
    from firmware_manager.config import load_settings
    from firmware_manager.errors import ManifestSchemaError
    from firmware_manager.firmware_repo import FirmwareDraft, publish

    root = tmp_path / "repo"
    root.mkdir()
    _seed_repo(root, settings_path)
    binary = tmp_path / "x.bin"
    binary.write_bytes(b"x")

    with pytest.raises(ManifestSchemaError):
        publish(
            root,
            FirmwareDraft(
                vendor="Linkdata",
                device_type="raid",
                model="3260-10i",
                version="2.10.0.6",
                bin_path=binary,
                adapter="MockAdapter",
                target_subdir="../outside",
            ),
            settings=load_settings(settings_path),
        )


def _seed_repo(root: Path, settings_path: Path) -> None:
    """在 ``root`` 下放一份最小的合法固件包（publish 需要仓库非空）。"""
    from firmware_manager.config import load_settings
    from firmware_manager.firmware_repo import FirmwareDraft, publish

    binary = root.parent / "seed.bin"
    binary.write_bytes(b"SEED" * 20)
    publish(
        root,
        FirmwareDraft(
            vendor="acme",
            device_type="raid",
            model="seed",
            version="1.0.0",
            bin_path=binary,
            adapter="MockAdapter",
        ),
        settings=load_settings(settings_path),
    )


# ---------------------------------------------------------------------- #
# V1.8：配置表只由人工编辑 YAML 维护（界面侧的结构断言）
# ---------------------------------------------------------------------- #
def test_view_products_dialog_never_writes_the_catalog() -> None:
    """「查看产品型号与固件」是**只读**视图：不得写 ``products.yaml``。

    这个对话框里曾有「同步固件仓库」，会把仓库里已入库的型号**并进配置表**
    （``save_catalog``）。V1.8 起配置表是"支持哪些型号"的唯一权威，只由人工
    编辑 YAML 维护 —— 自动追加会让支持列表被仓库现状牵着走（往仓库里拷一个包，
    就等于悄悄扩大了支持范围）。所以这里改成只读对比「检查固件仓库」。

    用**源码断言**而不是行为断言：比"点一下看文件变没变"更难绕过 ——
    谁把 ``save_catalog`` 接回这个函数，用例立刻红。
    刻意用 ``ast`` 解析源文件、**不 import** ``gui.main``：无头环境里 import
    PySide6 可能让解释器直接 abort（见 ``tests/test_gui_layout.py`` 的说明）。

    判据取 **AST 调用节点**而不是文本包含：函数体里（含嵌套的
    ``_check_repo_drift``）的 docstring 会**提到** ``save_catalog`` 这个名字
    （说明"以前是怎么写的"），文本匹配会把它误判成"还在写表"。
    """
    import ast

    # ⚠️ 必须扫**整个 gui/ 包**：V1.24 把 MainWindow 拆成了 mixin，
    #    ``_wizard_view_products`` 已经搬到 ``gui/wizard.py``。只扫 ``gui/main.py``
    #    的话，"找不到目标"会直接把用例变红 —— 红的原因却是"方法搬家了"，
    #    而不是"它开始写配置表了"，于是这条护栏彻底丧失区分能力。
    found = _gui_function_defs("_wizard_view_products")
    assert len(found) == 1, (
        f"gui/ 下应当恰好有一处 _wizard_view_products（实际 {len(found)} 处）；"
        "多了说明有人复制了一份、少了说明只读视图被删掉了"
    )
    _path, target, source = found[0]

    called = {
        node.func.id
        for node in ast.walk(target)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "save_catalog" not in called, (
        "只读视图里出现了 save_catalog 调用 —— 配置表会被自动改写（V1.8 口径：只由人工编辑 YAML）"
    )
    body = ast.get_source_segment(source, target) or ""
    assert "检查固件仓库" in body, "对比按钮不见了？界面文案与文档会对不上"


def test_catalog_module_has_no_auto_prune_helper() -> None:
    """``catalog`` 不再提供"自动清僵尸型号"的能力（V1.8）。

    ``prune_empty_products`` 曾在每次重载时把"目录下已无任何版本"的型号行删掉，
    于是"出厂预置、还没传固件"与"固件被删光"两种状态被一视同仁地抹掉。
    现在配置表的行只由人工增删，这个函数（及其 ``only_dirs`` 安全栓）一并删掉。
    """
    from firmware_manager import catalog

    assert not hasattr(catalog, "prune_empty_products")
    assert not hasattr(catalog, "_dirs_of_manifests")
    assert "removed_products" not in catalog.SyncResult.__dataclass_fields__


def _gui_python_files() -> list[Path]:
    """``gui/`` 包下全部模块（不含 ``__init__.py``）。

    ⚠️ 不再只看 ``gui/main.py``：V1.24 起 ``MainWindow`` 的方法分散在
    ``main.py`` / ``wizard.py`` / ``build.py`` / ``refresh.py`` 等 mixin 里，
    只分析一个文件会得到"方法不在集合里"这种**看起来像失败**的假信号。
    """
    gui_dir = Path(__file__).resolve().parents[1] / "gui"
    return sorted(path for path in gui_dir.glob("*.py") if path.name != "__init__.py")


def _gui_function_defs(name: str) -> list[tuple[Path, ast.FunctionDef, str]]:
    """在整个 ``gui/`` 包里找某个方法名，返回 ``(文件, 节点, 源码)``。"""
    hits: list[tuple[Path, ast.FunctionDef, str]] = []
    for path in _gui_python_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                hits.append((path, node, source))
    return hits


def _mainwindow_class_names() -> set[str]:
    """``MainWindow`` 自己 + 它的 mixin 基类名（按 ``gui/main.py`` 的类声明读）。"""
    main_py = Path(__file__).resolve().parents[1] / "gui" / "main.py"
    tree = ast.parse(main_py.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "MainWindow":
            names.add("MainWindow")
            for base in node.bases:
                if isinstance(base, ast.Name):
                    names.add(base.id)
    return names or {"MainWindow"}


def _unreachable_mainwindow_methods() -> set[str]:
    """``MainWindow``（含它的全部 mixin）里从任何入口都到不了的类方法。

    为什么要正经做可达性分析而不是 grep 方法名 —— 这一族类加起来 180+ 个方法，
    "名字只出现一次"会同时踩两个坑：

    * **假阳性**：``closeEvent`` 这类 Qt 回调只由框架调用，代码里当然搜不到引用；
    * **漏报**：死方法 A 调用 helper B，B 的名字就不止出现一次了（B 其实也是死的）。

    判据：
      根 = ``__init__`` + Qt 事件回调（按命名识别）+ **被 ``gui/`` 之外的文件
      引用过的方法**（tests 直接调它 = 它就是入口）；
      边 = 方法体里出现的 ``self.<name>``（``name`` 必须是本族类里的方法）。

    ⚠️ 只收**顶层** ClassDef 的方法：``_on_new_vendor`` 里有个**局部类**
    ``NewVendorDialog`` 也带 ``__init__``，用 ``ast.walk`` 扫全部 ClassDef 会让它
    **覆盖** ``MainWindow.__init__``，于是 BFS 从错误的根出发 ——
    ``_build_ui`` / ``_build_wizard_tab`` 这种铁定在用的方法会被整片误报成不可达
    （本机实测：33 个根只走到 122 个方法）。刻意用 ``ast`` 而不是 import
    ``gui.main``：无头环境 import PySide6 可能让解释器直接 abort。

    ⚠️ 2026-09-30 修：原来是"被 ``gui/main.py`` 之外的文件引用 = 入口"。
      MainWindow 拆成 mixin 后，``gui/wizard.py`` 也成了"外部文件" ——
      于是 ``_check_catalog_dirs`` 因为被 ``wizard.py`` 里那个**同样不可达**的
      ``_wizard_manage_products`` 引用，被判成"可达"，断言红得莫名其妙。
      现在"外部"严格指 ``gui/`` 包之外（tests / tools / scripts）。
    """
    import ast
    import re

    gui_dir = Path(__file__).resolve().parents[1] / "gui"
    class_names = _mainwindow_class_names()

    # Qt 自己会调的回调：没有代码内引用，但绝不是死代码。
    qt_callback = re.compile(
        r"^(close|paint|resize|move|show|hide|enter|leave|key|mouse|wheel|focus|"
        r"drag|drop|contextMenu|change|inputMethod|tablet|touch|gesture|native|"
        r"child|timer|custom|initStyleOption)\w*Event$|^eventFilter$|^event$"
    )

    methods: dict[str, ast.FunctionDef] = {}
    for path in _gui_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or node.name not in class_names:
                continue
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods[item.name] = item
    assert methods, f"gui/ 下没解析出 {sorted(class_names)} 的任何方法（类名改了？）"

    def self_attrs(node: ast.AST) -> set[str]:
        return {
            child.attr
            for child in ast.walk(node)
            if isinstance(child, ast.Attribute)
            and isinstance(child.value, ast.Name)
            and child.value.id == "self"
        }

    roots = {"__init__"} | {name for name in methods if qt_callback.match(name)}
    # 被 ``gui/`` 之外的文件引用过 = 它就是入口（tests 会直接调）。
    # ⚠️ 必须按 **AST 引用**（``Name`` / ``Attribute`` 节点）判定，**不能**用文本包含：
    #    本测试的 docstring 里就写着 ``_wizard_manage_products`` 这个名字，
    #    文本匹配会把"被断言的对象"自己变成根 → 断言恒成立、测不出任何东西
    #    （本机踩过：``unreachable`` 恒为空集）。AST 天然忽略字符串与注释。
    # ⚠️ 排除 ``_scratch/`` / ``_fixture/``：那是一次性脚本，不代表产品入口，
    #    但它们什么都敢调，会把死方法"救活"成可达。
    others = [
        path
        for path in (Path(__file__).resolve().parents[1]).rglob("*.py")
        if gui_dir.resolve() not in path.resolve().parents
        and not any(
            part
            in {
                ".venv",
                "__pycache__",
                ".ruff_cache",
                ".pytest_cache",
                ".hypothesis",
                "_scratch",
                "_fixture",
            }
            for part in path.parts
        )
    ]
    referenced: set[str] = set()
    for path in others:
        try:
            other = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:  # pragma: no cover - 语法坏掉的脚本不该拖垮这条断言
            continue
        for node in ast.walk(other):
            if isinstance(node, ast.Attribute):
                referenced.add(node.attr)
            elif isinstance(node, ast.Name):
                referenced.add(node.id)
    roots |= referenced & methods.keys()
    roots &= methods.keys()

    reached: set[str] = set()
    queue = sorted(roots)
    while queue:
        name = queue.pop()
        if name in reached:
            continue
        reached.add(name)
        queue.extend(sorted((self_attrs(methods[name]) & methods.keys()) - reached))
    return set(methods) - reached


def test_gui_has_no_reachable_catalog_editor() -> None:
    """GUI 上**够不着**任何"编辑产品型号配置表"的对话框（V1.8 硬约束）。

    这是"配置表只由人工编辑 YAML 维护"的**机械保证**：不靠"记得别接回来"，
    而是靠这条断言 —— 谁把那个可编辑表格接进菜单 / 按钮，用例立刻红，
    逼一次显式决策。

    刻意**不删**那段代码（``_wizard_manage_products`` + ``_check_catalog_dirs``）：
    它记录了"为什么当时做成表格"（``firmware_dir`` 多一层少一层不会报错，
    表格里能当场看到该目录下已入库几个版本）—— 将来真要重新开放入口时不必重写。
    而且删代码并不更安全：重新实现同样的入口，风险照样回来，还少了这条测试兜着。
    同类的"V1.5 起从界面隐藏"的方法还有 ``_on_new_vendor``（它自己的 docstring
    就写明"方法本身保留"）、``_wizard_firmware``、``_wizard_manage``。
    """
    unreachable = _unreachable_mainwindow_methods()
    for name in ("_wizard_manage_products", "_check_catalog_dirs"):
        assert name in unreachable, (
            f"MainWindow 的 {name} 变成可达了 —— 说明有人把「编辑产品型号配置表」的入口"
            "接回了界面。V1.8 口径：GUI 不提供编辑该表的入口，"
            "维护只走文本编辑器改 config/products.yaml。"
        )


def test_cpld_upgrade_command_is_read_written_and_validated(tmp_path: Path) -> None:
    """`cpld_upgrade_command` 与 `upgrade_command` **同权**（2026-10-16 接通）。

    它以前只是 `ProductModel` 上的一个字段：YAML 读也不读、写也不写、也不校验 ——
    现场在表里怎么填都不生效，命令静默走 Adapter 内置模板（最坏的一类失败）。
    """
    command = "ps3cli /c{c_index} download cpld file={remote_fw}"
    product = _product(cpld_upgrade_command=command)
    assert product.cpld_upgrade_command == command

    path = tmp_path / "products.yaml"
    save_catalog(path, ProductCatalog(products=(product,)))
    # 判据取**行键**而不是子串：新表头注释里也会出现这个字段名。
    assert f"  cpld_upgrade_command: {command}" in path.read_text(encoding="utf-8")
    again = load_catalog(path)
    assert again.problems == ()
    assert again.products[0].cpld_upgrade_command == command

    # 归一与三道自证：与 upgrade_command 完全同一套（厂商写法 → 占位符）。
    rewritten = _product(cpld_upgrade_command="ps3cli /cx download cpld file=xx.bin")
    assert rewritten.cpld_upgrade_command == command
    for bad in (
        "storcli64 /c{c_index} download cpld file={remote_fw}",  # 可执行名 ≠ tool
        "ps3cli /c{c_index} download cpld",  # 缺 {remote_fw}
        "ps3cli /c{c_index} download cpld file={remote_fw}; id",  # shell 元字符
    ):
        with pytest.raises(ValueError):
            _product(cpld_upgrade_command=bad)


def test_cpld_upgrade_command_absent_stays_empty(tmp_path: Path) -> None:
    """没写这个键的行不受影响（Adapter 内置模板兜底），也不落一个空键。"""
    product = _product()
    assert product.cpld_upgrade_command == ""

    path = tmp_path / "products.yaml"
    save_catalog(path, ProductCatalog(products=(product,)))
    assert not [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("  cpld_upgrade_command:")
    ]


def test_bad_cpld_upgrade_command_skips_the_row_with_a_named_problem(tmp_path: Path) -> None:
    """写坏的 CPLD 命令必须**点名这个键**地拒掉整行，而不是静默忽略。"""
    path = tmp_path / "products.yaml"
    path.write_text(
        "version: 1\n"
        "products:\n"
        "- model: X100\n"
        "  vendor: Acme\n"
        "  device_type: raid\n"
        "  firmware_dir: raid/acme/x100\n"
        "  tool: ps3cli\n"
        "  cpld_upgrade_command: storcli64 /c{c_index} download cpld file={remote_fw}\n",
        encoding="utf-8",
    )
    loaded = load_catalog(path)
    assert loaded.products == ()
    assert any("cpld_upgrade_command" in item for item in loaded.problems), loaded.problems
