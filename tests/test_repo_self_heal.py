"""§28 V1.5：**删固件之后自动同步仓库清单**（V1.8 起不再动产品型号配置表）。

现场最常见的一种"仓库坏了"其实是**用户删固件**：清掉一个旧版本目录后，
``MANIFESTS.sha256`` 里还留着那一行，于是 ``verify_all()`` 报
"仓库完整性校验失败：缺失 …/manifest.yaml"，**整仓固件被拒绝加载** ——
用户只是删了一个不再用的包，却连其它卡都刷不了。

所以 V1.5 的自愈只认一种情况：**登记过、磁盘上已不存在**（= 被删）。
哈希不符 / 未登记仍然 fail-closed —— 那是篡改，§10.2 防的就是它。

**V1.8：``products.yaml`` 不再被自动改写。** 那张表是"支持哪些型号"的唯一权威，
只由人工编辑 YAML 维护（GUI 也不提供编辑入口）；删掉某型号的最后一个固件版本
**不会**带走它那一行 —— 型号仍然被支持，只是暂时没有可刷的固件。
本文件后半部分就是钉住这条口径的回归用例。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from firmware_manager.catalog import (
    ProductModel,
    load_catalog,
    save_catalog,
    sync_after_deletion,
)
from firmware_manager.config import Settings
from firmware_manager.errors import ManifestSchemaError
from firmware_manager.firmware_repo import FirmwareRepository, refresh_index

pytestmark = pytest.mark.failure_scenario

_MANIFEST = """\
manifest_version: 1
id: {identifier}
vendor: broadcom
device_type: raid
adapter: MockAdapter
identity:
  pci:
    - vendor: "1000"
      device: "10e2"
target_version: "{version}"
version:
  field: "FW Package"
  regex: "FW Package\\\\s+([0-9]+\\\\.[0-9]+)"
firmware:
  file: x.bin
  sha256: "{fw_sha}"
upgrade:
  tool: storcli64
  min_tool_version: "007.1005"
verify:
  expected_version: "{version}"
rollback:
  supported: false
  rollback_class: C
"""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _add_version(root: Path, *, model: str, version: str, image: bytes = b"IMAGE") -> Path:
    """在 ``root/raid/broadcom/<model>/<version>/`` 下放一个可加载的固件包。"""
    version_dir = root / "raid" / "broadcom" / model / version
    version_dir.mkdir(parents=True, exist_ok=True)
    (version_dir / "x.bin").write_bytes(image)
    fw_sha = _sha256(image)
    (version_dir / "manifest.yaml").write_text(
        _MANIFEST.format(identifier=f"broadcom-{model}-{version}", version=version, fw_sha=fw_sha),
        encoding="utf-8",
    )
    return version_dir


def _repo(root: Path) -> FirmwareRepository:
    return FirmwareRepository(root, settings=Settings())


def test_deleted_firmware_no_longer_blocks_the_whole_repo(tmp_path: Path) -> None:
    """删掉一个版本目录后：仓库照常加载，清单里那一行也被自动剔除。"""
    root = tmp_path / "firmware"
    _add_version(root, model="9560-16i", version="2.10.0.6")
    gone = _add_version(root, model="9560-16i", version="6.14", image=b"OLD-IMAGE")
    refresh_index(root)

    # 手工删目录（模拟用户在文件管理器里删掉旧版本）
    for child in gone.iterdir():
        child.unlink()
    gone.rmdir()

    repo = _repo(root)
    manifests = repo.load_all()
    assert len(manifests) == 1, manifests
    assert manifests[0].target_version == "2.10.0.6"
    # 自愈结果要能被界面记进日志（悄悄改文件不吭声比报错更糟）
    assert any("6.14" in entry for entry in repo.healed_entries), repo.healed_entries
    # 清单真的被重写过：再读一次不应该再出现那条失效登记
    assert "6.14" not in (root / "MANIFESTS.sha256").read_text(encoding="utf-8")


def test_tampered_manifest_is_still_rejected(tmp_path: Path) -> None:
    """哈希不符 = 篡改，**不自愈**（§10.2 fail-closed）。"""
    root = tmp_path / "firmware"
    version_dir = _add_version(root, model="9560-16i", version="2.10.0.6")
    refresh_index(root)

    (version_dir / "manifest.yaml").write_text(
        (version_dir / "manifest.yaml")
        .read_text(encoding="utf-8")
        .replace("storcli64", "evil-tool"),
        encoding="utf-8",
    )

    repo = FirmwareRepository(root, settings=Settings())
    with pytest.raises(ManifestSchemaError, match="完整性校验失败"):
        repo.load_all()
    assert repo.healed_entries == ()
    # 清单没有被"顺手修好"
    assert "2.10.0.6" in (root / "MANIFESTS.sha256").read_text(encoding="utf-8")


def test_unregistered_manifest_is_still_rejected(tmp_path: Path) -> None:
    """自愈只删条目、**不新增**条目：塞进来的 YAML 仍然算未登记。"""
    root = tmp_path / "firmware"
    _add_version(root, model="9560-16i", version="2.10.0.6")
    refresh_index(root)
    # 再塞一个包但不刷新索引 —— 这正是 §10.2 要拦的"塞一个 YAML 就能刷任意内容"
    _add_version(root, model="9560-16i", version="9.99", image=b"SMUGGLED")

    with pytest.raises(ManifestSchemaError, match="未在"):
        _repo(root).load_all()
    # 自愈走过了，但清单里并没有多出 9.99 那一行
    assert "9.99" not in (root / "MANIFESTS.sha256").read_text(encoding="utf-8")


def test_deleting_every_package_reports_no_firmware_instead_of_integrity_error(
    tmp_path: Path,
) -> None:
    """全部删光时报"仓库里没有固件"（用户能懂），而不是"完整性校验失败"。"""
    root = tmp_path / "firmware"
    version_dir = _add_version(root, model="9560-16i", version="2.10.0.6")
    refresh_index(root)

    for child in version_dir.iterdir():
        child.unlink()
    version_dir.rmdir()

    with pytest.raises(ManifestSchemaError, match="未找到任何"):
        _repo(root).load_all()


def test_sync_after_deletion_fixes_index_and_keeps_every_catalog_row(
    tmp_path: Path,
) -> None:
    """删固件只修仓库清单；配置表的行**一行都不动**（V1.8）。"""
    root = tmp_path / "firmware"
    _add_version(root, model="9560-16i", version="2.10.0.6")
    old = _add_version(root, model="9440-8i", version="6.14", image=b"OLD")
    refresh_index(root)

    catalog_path = tmp_path / "config" / "products.yaml"
    catalog_path.parent.mkdir(parents=True)
    save_catalog(
        catalog_path,
        [
            ProductModel(
                model="9560-16i",
                vendor="broadcom",
                device_type="raid",
                firmware_dir="raid/broadcom/9560-16i",
                tool="storcli64",
            ),
            ProductModel(
                model="9440-8i",
                vendor="broadcom",
                device_type="raid",
                firmware_dir="raid/broadcom/9440-8i",
                tool="storcli64",
            ),
        ],
    )

    for child in old.iterdir():
        child.unlink()
    old.rmdir()

    result = sync_after_deletion(catalog_path, root)
    assert result.changed is True
    assert any("6.14" in entry for entry in result.pruned_manifests), result
    # 仓库能正常加载（清单已修好）
    assert len(_repo(root).load_all()) == 1
    # 配置表原封不动：9440-8i 的固件没了，但它仍然是被支持的型号
    assert [item.model for item in load_catalog(catalog_path)] == ["9560-16i", "9440-8i"]


def test_deleting_the_last_version_of_a_model_keeps_its_catalog_row(
    tmp_path: Path,
) -> None:
    """**表里的行只由人工增删**（V1.8）：删光某型号的固件，那一行仍然留着。

    配置表是"支持哪些型号"的唯一权威。出厂预置但还没传固件的型号、以及固件刚被
    删光的型号，表面上都是"目录里没有版本"，但它们**同样**该留在表里：
    前者等着第一次上传，后者随时可能再传一版。以前会自动清掉后者，
    于是"支持列表"被仓库现状牵着走 —— 现在不会了。
    """
    root = tmp_path / "firmware"
    old = _add_version(root, model="9560-16i", version="6.14", image=b"OLD")
    refresh_index(root)

    catalog_path = tmp_path / "config" / "products.yaml"
    catalog_path.parent.mkdir(parents=True)
    save_catalog(
        catalog_path,
        [
            ProductModel(
                model="9560-16i",
                vendor="broadcom",
                device_type="raid",
                firmware_dir="raid/broadcom/9560-16i",
                tool="storcli64",
            ),
            ProductModel(
                model="9600-24i",
                vendor="broadcom",
                device_type="raid",
                firmware_dir="raid/broadcom/9600-24i",
                tool="storcli64",
            ),
        ],
    )

    for child in old.iterdir():
        child.unlink()
    old.rmdir()

    result = sync_after_deletion(catalog_path, root)
    assert any("6.14" in entry for entry in result.pruned_manifests), result
    # 两行都在：9560-16i 的固件刚被删光，9600-24i 从未传过固件 —— 都不该被移除
    assert [item.model for item in load_catalog(catalog_path)] == ["9560-16i", "9600-24i"]


def test_sync_after_deletion_is_a_noop_when_nothing_was_deleted(tmp_path: Path) -> None:
    """没删东西就不该动清单：同步是"顺手做的家务"，但不能没事找事。

    注意"没删东西"**不等于"什么都不做"**：``sync_after_deletion`` 的第二步（把 manifest
    声明的 ``identity.pci`` 回填进 ``products.yaml`` 的 ``pci_ids``）与"有没有删固件"
    无关 —— 它幂等、无变化不写盘，所以本用例同时钉住"清单不动"与"第二次同步
    彻底无变化"这两件事。``pci_ids`` 是"用 PCI ID 反查型号"这条链路的配置表一侧，
    缺了它，型号名读不回来的现场就只能靠字符串猜。
    """
    root = tmp_path / "firmware"
    _add_version(root, model="9560-16i", version="2.10.0.6")
    refresh_index(root)
    catalog_path = tmp_path / "config" / "products.yaml"
    catalog_path.parent.mkdir(parents=True)
    save_catalog(
        catalog_path,
        [
            ProductModel(
                model="9560-16i",
                vendor="broadcom",
                device_type="raid",
                firmware_dir="raid/broadcom/9560-16i",
                tool="storcli64",
            ),
        ],
    )
    before = (root / "MANIFESTS.sha256").read_text(encoding="utf-8")

    result = sync_after_deletion(catalog_path, root)
    # 1) 没删固件 → 清单不该被改动
    assert result.pruned_manifests == ()
    assert (root / "MANIFESTS.sha256").read_text(encoding="utf-8") == before
    # 2) manifest 声明的 PCI 身份要回填进配置表（与"有没有删"无关的一步）
    assert result.pci_backfilled == ("broadcom 9560-16i（RAID）",), result
    assert [item.pci_ids for item in load_catalog(catalog_path)] == [("1000:10e2",)]
    # 3) 幂等：再同步一次不该再有任何变化，也不该再写盘
    assert sync_after_deletion(catalog_path, root).changed is False


# ---------------------------------------------------------------------- #
# 清单损坏：自愈必须能重建，而不是整仓拒载（P2）
# ---------------------------------------------------------------------- #
def test_corrupt_index_is_rebuilt_instead_of_rejecting_the_whole_repo(tmp_path: Path) -> None:
    """索引写一半损坏（文件在、解析不出）：自愈按磁盘现状重建，整仓照常加载。

    旧实现里 find_problems 把 ManifestSchemaError 吞成"无问题"，heal_index 直接
    返回，verify_all 再报 FW_MISSING —— 自愈恰好拒绝工作，用户看到的是"整仓固件
    都没了"。
    """
    root = tmp_path / "firmware"
    _add_version(root, model="9560-16i", version="2.10.0.6")
    refresh_index(root)
    index = root / "MANIFESTS.sha256"
    index.write_text("半截索引内容\n", encoding="utf-8")  # 模拟写到一半断电

    repo = _repo(root)
    assert repo.heal_index() == ()
    # 重建后清单可解析且登记完整，不再整仓拒载
    assert repo.validator.verify_all().is_success
    assert len(repo.load_all()) == 1
    assert "manifest.yaml" in index.read_text(encoding="utf-8")
    assert repo.integrity_check().is_success


def test_missing_index_is_not_silently_rebuilt(tmp_path: Path) -> None:
    """清单**根本不存在**时绝不自动生成：那会让未登记的 manifest 悄悄过关（§10.2）。"""
    root = tmp_path / "firmware"
    _add_version(root, model="9560-16i", version="2.10.0.6")
    refresh_index(root)
    (root / "MANIFESTS.sha256").unlink()

    repo = _repo(root)
    assert repo.heal_index() == ()
    assert not (root / "MANIFESTS.sha256").exists(), "清单缺失时被自动重建了"
    with pytest.raises(ManifestSchemaError, match="缺少完整性清单"):
        repo.load_all()
