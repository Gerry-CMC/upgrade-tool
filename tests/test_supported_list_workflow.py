"""§28 V1.8：**「支持的设备列表」这套用法**的端到端验收。

用户的三条要求（2026-09-22）：

1. 出厂时**没有**对应的固件；
2. 用户使用时，**仅能针对支持的设备列表上传固件**；
3. 新产品发布时，**仅维护该表即可**（改 ``config/products.yaml`` 一行）。

这里走**真实链路** —— 真的 ``publish()`` / ``versions_of()`` /
``sync_after_deletion()`` / ``load_catalog()``，不是 mock。因为这三条都属于
"错了会静默出事故"的类型：固件落到别的目录不报错、型号行被自动删掉不报错、
表外型号溜进列表也不报错 —— 而症状都要到刷写现场才出现。

⚠️ 刻意**不读项目里真实的** ``config/products.yaml``：那张表的出厂内容会变
（现场会删掉不再需要的固件），断言"有 8 个型号 / 4 个有固件"这种用例会无端变红
（``tests/test_gui_layout.py`` 就栽过一次）。本文件自己造表、自己造仓库。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.catalog import (
    ProductCatalog,
    ProductModel,
    load_catalog,
    save_catalog,
    sync_after_deletion,
    versions_of,
)
from firmware_manager.config import Settings
from firmware_manager.firmware_repo import (
    FirmwareDraft,
    FirmwareRepository,
    publish,
)

pytestmark = pytest.mark.failure_scenario


def _product(model: str, *, firmware_dir: str, device_type: str = "raid") -> ProductModel:
    return ProductModel(
        model=model,
        vendor="acme",
        device_type=device_type,
        firmware_dir=firmware_dir,
        tool="acmectl",
        adapter="MockAdapter",
    )


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[Path, Path]:
    """``(配置表路径, 固件仓库根)`` —— 出厂态：表里有型号，仓库里一个固件都没有。

    仓库里放一个"种子包"只是为了把仓库立起来（``publish`` 需要仓库非空、
    索引要能算），它对应的型号**不在**配置表里 —— 这正是"表是权威、仓库只是存放处"。
    """
    catalog_path = tmp_path / "config" / "products.yaml"
    catalog_path.parent.mkdir(parents=True)
    save_catalog(
        catalog_path,
        [
            _product("9560-16i", firmware_dir="raid/acme/9560-16i"),
            _product("9400-8i", firmware_dir="raid/acme/9400-8i"),
            _product("x710", firmware_dir="nic/acme/x710", device_type="nic"),
        ],
    )

    root = tmp_path / "firmware"
    root.mkdir()
    seed = tmp_path / "seed.bin"
    seed.write_bytes(b"SEED" * 64)
    publish(
        root,
        FirmwareDraft(
            vendor="acme",
            device_type="raid",
            model="seed",
            version="1.0.0",
            bin_path=seed,
            adapter="MockAdapter",
            target_subdir="raid/acme/seed",
        ),
    )
    return catalog_path, root


def test_factory_state_has_models_but_no_firmware(workspace: tuple[Path, Path]) -> None:
    """要求 1：出厂态 = 表里有型号、仓库里**一个固件都没有**。

    这些型号仍然出现在「选择产品型号」下拉里（下拉的来源就是这张表）——
    所以现场第一步就能选到自己的卡，哪怕还没传过任何固件。
    """
    catalog_path, root = workspace
    catalog = load_catalog(catalog_path)

    assert len(catalog) == 3, [p.model for p in catalog]
    assert [p.model for p in catalog if versions_of(root, p)] == []
    # 每个型号都还在下拉里（key 是界面选择集的单位）
    assert all(p.key in catalog.keys for p in catalog)


def test_upload_lands_in_the_directory_declared_by_the_table(
    workspace: tuple[Path, Path],
) -> None:
    """要求 2：上传固件只能"针对表里的型号"，落点由表里的 ``firmware_dir`` 决定。

    GUI 的「上传固件」就是把 ``product.firmware_dir`` 当 ``target_subdir``
    传进 ``publish()`` —— 落点**不是**按 ``类型/厂商/型号`` 重新推一遍，
    因为现场目录命名未必与厂商名一致（例如 ``raid/Linkdata/3260-10i``）。
    """
    catalog_path, root = workspace
    catalog = load_catalog(catalog_path)
    target = next(p for p in catalog if p.model == "9400-8i")

    image = root.parent / "9400-8i.bin"
    image.write_bytes(b"HBA-FW" * 128)
    result = publish(
        root,
        FirmwareDraft(
            vendor=target.vendor,
            device_type=target.device_type,
            model=target.model,
            version="9.9.0.0",
            bin_path=image,
            adapter=target.adapter,
            tool=target.tool,
            target_subdir=target.firmware_dir,
        ),
    )

    assert result.integrity_ok, result.integrity_message
    assert result.manifest_path.parent == root / target.firmware_dir / "9.9.0.0"
    # 上传后版本立刻出现在「目标版本」下拉里（versions_of 现算，不写进表）
    assert versions_of(root, target) == ("9.9.0.0",)
    # 表本身没被改动：版本不落表，避免"加了新版本表就过期"
    assert load_catalog(catalog_path) == catalog


def test_deleting_the_last_version_keeps_the_row_and_heals_the_index(
    workspace: tuple[Path, Path],
) -> None:
    """要求 1 + 3：删光某型号的固件后，**表行留着**，而仓库清单照旧自愈。

    V1.8 前这里会把那一行从 ``products.yaml`` 里抹掉，于是"出厂预置、还没传固件"
    与"固件被删光"两种状态被一视同仁地删掉 —— 支持列表被仓库现状牵着走。
    现在只有清单会自愈（那是防"删一个包锁死整仓"的必需机制）。
    """
    catalog_path, root = workspace
    target = next(p for p in load_catalog(catalog_path) if p.model == "9400-8i")
    image = root.parent / "9400-8i.bin"
    image.write_bytes(b"HBA-FW" * 128)
    publish(
        root,
        FirmwareDraft(
            vendor=target.vendor,
            device_type=target.device_type,
            model=target.model,
            version="9.9.0.0",
            bin_path=image,
            adapter=target.adapter,
            target_subdir=target.firmware_dir,
        ),
    )
    version_dir = root / target.firmware_dir / "9.9.0.0"
    assert version_dir.is_dir()

    before = [p.model for p in load_catalog(catalog_path)]
    for child in version_dir.iterdir():
        child.unlink()
    version_dir.rmdir()

    synced = sync_after_deletion(catalog_path, root)

    assert synced.pruned_manifests, synced  # 清单里那条失效登记被剔除了
    assert len(list(FirmwareRepository(root, settings=Settings()).load_all())) >= 1
    after = [p.model for p in load_catalog(catalog_path)]
    assert after == before, f"配置表的行被自动改动了：{before} -> {after}"
    assert "9400-8i" in after  # 型号仍被支持，只是暂时没有可刷的固件
    assert versions_of(root, target) == ()


def test_model_outside_the_table_cannot_slip_in(workspace: tuple[Path, Path]) -> None:
    """要求 3：表外型号**不会**自己溜进支持列表。

    没有表行就没有 ``firmware_dir``，调用方给不出 ``target_subdir`` ——
    ``publish()`` 会退化成按 ``类型/厂商/型号`` 推导（这是 CLI 的路径，
    GUI 走不到：它的型号下拉就是这张表）。
    但**关键在最后一条断言**：无论怎么传，配置表都不会自动多出一行。
    """
    catalog_path, root = workspace
    image = root.parent / "outside.bin"
    image.write_bytes(b"X" * 32)

    result = publish(
        root,
        FirmwareDraft(
            vendor="acme",
            device_type="raid",
            model="not-in-list",
            version="1.0.0",
            bin_path=image,
            adapter="MockAdapter",
        ),
    )

    assert result.manifest_path.parent == root / "raid" / "acme" / "not-in-list" / "1.0.0"
    assert "not-in-list" not in [p.model for p in load_catalog(catalog_path)]


def test_catalog_round_trips_unchanged_through_a_sync(workspace: tuple[Path, Path]) -> None:
    """要求 3：一次同步（含 PCI 回填）不该动到"支持哪些型号"这一层。

    出厂交付的表拷进去、跑一次同步，型号集合必须原样 —— 这是"只维护该表"
    能成立的前提。
    """
    catalog_path, root = workspace
    before = ProductCatalog(products=load_catalog(catalog_path).products, source=catalog_path)

    sync_after_deletion(catalog_path, root)
    sync_after_deletion(catalog_path, root)  # 幂等：再来一次也不该有变化

    after = load_catalog(catalog_path)
    assert [p.key for p in after] == [p.key for p in before]
    assert [p.firmware_dir for p in after] == [p.firmware_dir for p in before]
