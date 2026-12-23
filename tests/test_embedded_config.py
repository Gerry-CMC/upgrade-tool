"""客户版配置封存（`config/products.yaml` / `vendor_mask.yaml` 不落明文）的回归用例。

**这套用例守的是哪条边界**：交付给客户的产物里，产品型号配置表与全局厂商脱敏表
不能有可读文本 —— 客户读到脱敏表就等于知道"哪个厂商被藏起来了"，脱敏立即失效。
实现见 :mod:`firmware_manager.config_codec`（三级读取 + "只顶替本程序自己的表"）
与 :mod:`firmware_manager._embedded_config`（内置载荷）。

**为什么"生成物与仓库明文同步"必须由测试兜住**：内置载荷是**生成物**
（`packaging/embed_config.py`）。开发者改了 `config/*.yaml` 却忘了重新生成时，
客户机上的出厂表就是旧的 —— 而且不会有任何报错，只表现为"表里少了几个型号"。
这条断言把那次遗忘变成一次红。
"""

from __future__ import annotations

import base64
import importlib.util
from pathlib import Path

import pytest

from firmware_manager import config_codec
from firmware_manager._embedded_config import products_text, vendor_mask_text
from firmware_manager.catalog import ProductCatalog, load_catalog, save_catalog
from firmware_manager.product_scope import compile_vendor_log_mask, mask_vendor_path
from firmware_manager.vendor_mask import VendorMaskTable, load_vendor_mask

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config"
PRODUCTS_YAML = CONFIG / "products.yaml"
VENDOR_MASK_YAML = CONFIG / "vendor_mask.yaml"
EMBEDDED_MODULE = ROOT / "firmware_manager" / "_embedded_config.py"
GENERATOR = ROOT / "packaging" / "embed_config.py"


def _load_generator():
    """按路径加载 `packaging/embed_config.py`（它不是可导入的包成员）。"""
    spec = importlib.util.spec_from_file_location("_fm_embed_config", GENERATOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read(path: Path) -> str:
    """与生成器同一口径的字节级读取（不经通用换行归一）。"""
    return path.read_bytes().decode("utf-8")


@pytest.fixture
def sealed_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把"本程序的数据根"临时指到 `tmp_path`，并造出它下面的 `config/`。

    于是 `<tmp>/config/products.yaml` 就成了"**本程序自己的**配置表"，可以安全地
    演练客户封存布局（不动仓库里那份真表）。判据见 :func:`config_codec.is_own_config`。
    """
    monkeypatch.setattr(config_codec, "DATA_ROOT", tmp_path)
    root = tmp_path / "config"
    root.mkdir(parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------- #
# 生成物 ↔ 唯一真源
# ---------------------------------------------------------------------- #
def test_embedded_payload_round_trips_the_repo_plaintext() -> None:
    """载荷解出来必须与仓库里那两份明文**逐字相同**（真源只有一处）。"""
    assert products_text() == _read(PRODUCTS_YAML)
    assert vendor_mask_text() == _read(VENDOR_MASK_YAML)


def test_embedded_module_is_in_sync_with_the_generator() -> None:
    """忘了重新生成内置载荷时必须红 —— 否则客户机会静默用上过期的出厂表。

    判据按**载荷解码后的明文**算，而不是生成源码逐字相等：zlib 压缩字节流随
    zlib / Python 版本变化（CI 的 py3.10 与 py3.14 产出不同字节，但解压后一致），
    逐字比对会把语义完全正确的生成物误判成过期（2026-11-19 实测）。
    """
    generator = _load_generator()
    assert generator.sync_state()[0] is True, (
        "firmware_manager/_embedded_config.py 与 config/*.yaml 不同步："
        "改过配置表 / 脱敏表之后要跑 python packaging/embed_config.py"
    )
    # 双保险：直接断言解码后的载荷与唯一真源逐字一致。
    assert products_text() == _read(PRODUCTS_YAML)
    assert vendor_mask_text() == _read(VENDOR_MASK_YAML)


def test_embedded_module_source_carries_no_plaintext() -> None:
    """生成物的**源码**里扫不到任何厂家数据 —— 这正是"再套一层编码"的全部意义。

    只扫数据、不扫中文说明：载荷模块的 docstring 里当然会出现"产品""脱敏"这类词，
    那不是秘密；秘密是**型号 / 真实厂商名 / PCI ID / 命令模板**。

    实测背景（2026-10-29）：Nuitka **不混淆字符串常量** —— 在改动前的产物 exe 里
    能直接扫到 `catalog.py` 的 `_CATALOG_HEADER`、`Sugon` / `Linkdata` /
    工具名与 `ResetNow` 等字面量。所以"把 YAML 搬进 Python 常量"不等于藏起来。
    """
    source = EMBEDDED_MODULE.read_text(encoding="utf-8")
    catalog = load_catalog(PRODUCTS_YAML)
    secrets = {product.vendor for product in catalog} | {product.model for product in catalog}
    for product in catalog:
        if product.upgrade_command:
            secrets.add(product.upgrade_command)
    checked = 0
    for secret in sorted(secrets):
        if len(secret) < 4:
            # 太短的串（如两字母厂商代号）会与普通英文 / 路径偶然撞车，扫不出结论。
            continue
        checked += 1
        assert secret not in source, f"生成物源码里出现了厂家数据 {secret!r}：载荷被写成了明文？"
    assert checked >= 20, f"只扫到 {checked} 条厂家数据，断言形同虚设（配置表读空了吗？）"


def test_embedded_payload_is_ascii_base64() -> None:
    """载荷只含 base64 字符：一旦混进一段原文，这条先红。"""
    alphabet = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")
    module_source = EMBEDDED_MODULE.read_text(encoding="utf-8")
    for name, label in (("_PRODUCTS_CHUNKS", "产品"), ("_VENDOR_MASK_CHUNKS", "脱敏")):
        chunks = _generator_chunks(module_source, name)
        assert chunks, f"{label}载荷是空的：生成器没把 config/*.yaml 搬进来"
        for chunk in chunks:
            assert set(chunk) <= alphabet, f"{label}载荷里混进了非 base64 字符"


def _generator_chunks(module_source: str, name: str) -> list[str]:
    """从生成物源码里抠出某个 chunk 元组里的字符串字面量（只为上面的断言服务）。"""
    head = module_source.split(name + ": Final[tuple[str, ...]] = (", 1)[1]
    body = head.split(")\n", 1)[0]
    return [part.strip().removesuffix(",").strip('"') for part in body.splitlines() if part.strip()]


# ---------------------------------------------------------------------- #
# 「本程序自己的表」这条边界
# ---------------------------------------------------------------------- #
def test_is_own_config_matches_only_the_shipped_config_dir(
    sealed_root: Path, tmp_path: Path
) -> None:
    """`is_own_config` 只认**数据根 config/ 下的那一层**，别处同名文件都不算。"""
    assert config_codec.is_own_config(sealed_root / "products.yaml")
    assert config_codec.is_own_config(sealed_root / "vendor_mask.yaml")
    assert not config_codec.is_own_config(tmp_path / "products.yaml")
    assert not config_codec.is_own_config(sealed_root / "elsewhere" / "products.yaml")


def test_foreign_catalog_path_stays_empty(tmp_path: Path) -> None:
    """**规则边界**：本程序自己以外的路径缺位仍旧是"空表"，绝不被出厂表顶替。

    防的症状是"我指到自己的仓库，界面上却冒出一堆我没配过的型号" —— 用户问的是
    "那份文件"，拿本程序的出厂表去答是答非所问。既有测试
    （`tests/test_product_catalog.py` / `tests/test_gui_wizard_dialogs.py`）钉的
    就是这个语义，这里再钉一次。
    """
    assert not load_catalog(tmp_path / "products.yaml")
    assert not load_vendor_mask(tmp_path / "vendor_mask.yaml")


# ---------------------------------------------------------------------- #
# 三级读取
# ---------------------------------------------------------------------- #
def test_plaintext_wins_over_embedded(sealed_root: Path) -> None:
    """开发 / 运维布局：明文在，行为与引入封存机制之前**完全一致**（不封存）。"""
    target = sealed_root / "products.yaml"
    target.write_text(_read(PRODUCTS_YAML), encoding="utf-8")
    catalog = load_catalog(target)
    assert catalog.sealed is False
    assert catalog.source == target
    assert [p.model for p in catalog] == [p.model for p in load_catalog(PRODUCTS_YAML)]


def test_missing_plaintext_falls_back_to_embedded(sealed_root: Path) -> None:
    """客户布局：交付目录里没有明文 → 命中内置载荷，且**表内容一模一样**。"""
    target = sealed_root / "products.yaml"
    assert not target.exists()
    catalog = load_catalog(target)
    assert catalog.sealed is True
    assert catalog.problems == ()
    reference = load_catalog(PRODUCTS_YAML)
    assert [p.model for p in catalog] == [p.model for p in reference]
    assert [p.vendor for p in catalog] == [p.vendor for p in reference]
    assert catalog.enabled_products == reference.enabled_products


def test_allow_embedded_false_reports_nothing(sealed_root: Path) -> None:
    """`allow_embedded=False`：只看磁盘上写了什么（诊断 / 测试用）。"""
    assert not load_catalog(sealed_root / "products.yaml", allow_embedded=False)
    assert not load_vendor_mask(sealed_root / "vendor_mask.yaml", allow_embedded=False)


def test_sealed_sidecar_wins_over_embedded(sealed_root: Path) -> None:
    """客户机上工具自己写出来的那份（`.enc`）必须优先于出厂内置表。"""
    target = sealed_root / "products.yaml"
    config_codec.sealed_sidecar(target).write_text(
        config_codec.encode_payload(
            "version: 1\nproducts:\n- model: only-in-sidecar\n  vendor: acme\n"
            "  device_type: nic\n  firmware_dir: nic/acme/only-in-sidecar\n"
        ),
        encoding="utf-8",
    )
    catalog = load_catalog(target)
    assert catalog.sealed is True
    assert [p.model for p in catalog] == ["only-in-sidecar"]


def test_broken_sidecar_falls_back_to_embedded(sealed_root: Path) -> None:
    """密文坏了**不比"没有这份配置"更糟**：退回内置，而不是让界面起不来。"""
    target = sealed_root / "products.yaml"
    config_codec.sealed_sidecar(target).write_text("这不是 base64 !!", encoding="utf-8")
    catalog = load_catalog(target)
    assert catalog.sealed is True
    assert [p.model for p in catalog] == [p.model for p in load_catalog(PRODUCTS_YAML)]


# ---------------------------------------------------------------------- #
# 写盘：客户机绝不再落明文
# ---------------------------------------------------------------------- #
def test_save_in_sealed_layout_writes_only_ciphertext(sealed_root: Path) -> None:
    """**这条是整件事的核心断言**：客户机上任何一次写入都不得凭空造出明文配置表。"""
    target = sealed_root / "products.yaml"
    source = load_catalog(PRODUCTS_YAML)
    dest = save_catalog(target, source)

    assert dest == config_codec.sealed_sidecar(target)
    assert not target.exists(), "封存布局下写出了明文 products.yaml —— 封存直接失效"
    assert dest.is_file()

    blob = dest.read_text(encoding="utf-8")
    assert "Linkdata" not in blob
    assert "upgrade_command" not in blob

    reloaded = load_catalog(target)
    assert reloaded.sealed is True
    assert [p.model for p in reloaded] == [p.model for p in source]
    assert [p.upgrade_command for p in reloaded] == [p.upgrade_command for p in source]


def test_save_in_dev_layout_keeps_writing_plaintext_with_backup(sealed_root: Path) -> None:
    """开发 / 运维布局：明文在，照旧就地更新明文并留 `.bak`（改动前的行为）。"""
    target = sealed_root / "products.yaml"
    target.write_text(_read(PRODUCTS_YAML), encoding="utf-8")
    source = load_catalog(target)

    dest = save_catalog(target, source)
    assert dest == target
    assert target.is_file()
    assert target.with_suffix(target.suffix + ".bak").is_file()
    assert not config_codec.sealed_sidecar(target).exists()
    assert load_catalog(target).sealed is False


def test_save_outside_the_shipped_dir_keeps_writing_plaintext(tmp_path: Path) -> None:
    """**规则边界**：用户指定的别处路径照旧写明文（那是他的文件）。

    把它悄悄变成 `.enc` 只会让人找不到自己刚存的东西。
    """
    target = tmp_path / "products.yaml"
    dest = save_catalog(target, load_catalog(PRODUCTS_YAML))
    assert dest == target
    assert target.is_file()
    assert not config_codec.sealed_sidecar(target).exists()


def test_sealed_flag_survives_catalog_edits() -> None:
    """`with_product` / `without` 必须把 `sealed` 带过去 —— 丢了就当开发机处理。"""
    sealed = ProductCatalog(products=load_catalog(PRODUCTS_YAML).products, sealed=True)
    first = sealed.products[0]
    assert sealed.with_product(first.with_changes(tool=first.tool)).sealed is True
    assert sealed.without(first.key).sealed is True
    assert ProductCatalog().sealed is False


# ---------------------------------------------------------------------- #
# 全局脱敏表同构
# ---------------------------------------------------------------------- #
def test_vendor_mask_falls_back_to_embedded(sealed_root: Path) -> None:
    """脱敏表在客户机上同样读不到明文，但**效果一样**（sugon 仍被隐藏）。"""
    target = sealed_root / "vendor_mask.yaml"
    mask = load_vendor_mask(target)
    assert mask.sealed is True
    assert mask.vendors == load_vendor_mask(VENDOR_MASK_YAML).vendors
    assert mask.problems == ()
    # 这张表的存在理由：读到它就等于知道谁被藏了 —— 现在读不到了。
    assert mask.vendors.get("sugon") == ""


def test_vendor_mask_plaintext_wins(sealed_root: Path) -> None:
    target = sealed_root / "vendor_mask.yaml"
    target.write_text("version: 1\nvendors:\n  acme: 通用\n", encoding="utf-8")
    mask = load_vendor_mask(target)
    assert mask.sealed is False
    assert mask.vendors == {"acme": "通用"}
    assert isinstance(mask, VendorMaskTable)


# ---------------------------------------------------------------------- #
# 逐段洗路径（客户版界面口径）
# ---------------------------------------------------------------------- #
def test_mask_vendor_path_drops_the_hidden_segment() -> None:
    """厂商被留空时整段消失，不留 `ib//I400GS1` 那种"这里抹掉过一个名字"的空洞。"""
    assert mask_vendor_path("ib/Sugon/I400GS1", None) == "ib/Sugon/I400GS1"
    rule = compile_vendor_log_mask({"sugon": ""})
    assert rule is not None
    assert mask_vendor_path("ib/Sugon/I400GS1", rule) == "ib/I400GS1"


# ---------------------------------------------------------------------- #
# 编解码
# ---------------------------------------------------------------------- #
def test_codec_round_trips_unicode_and_is_not_plaintext() -> None:
    text = "version: 1\nproducts:\n- model: 9500-16i  # 中文注释\n"
    blob = config_codec.encode_payload(text)
    assert config_codec.decode_payload(blob) == text
    assert "9500-16i" not in blob
    assert set(blob) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


def test_codec_rejects_broken_payloads() -> None:
    with pytest.raises(ValueError):
        config_codec.decode_payload("!!! not base64 !!!")
    with pytest.raises(ValueError):
        config_codec.decode_payload(base64.b64encode(b"not zlib").decode("ascii"))


def test_sealed_sidecar_keeps_the_full_name() -> None:
    """`products.yaml` → `products.yaml.enc`（不是 `products.enc`）。"""
    assert config_codec.sealed_sidecar("a/b/products.yaml").name == "products.yaml.enc"
