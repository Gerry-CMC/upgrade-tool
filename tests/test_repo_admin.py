"""§10 固件仓库维护（改已有固件 / 改厂商 / 删包）—— GUI 与 CLI 共用服务层的回归网。

这些用例钉住的是**最容易静默出错**的几件事：

* "改元信息"绝不能顺手洗掉人工校准过的 PCI ID（换镜像场景），
  但"我就是要改它"时必须改得动（编辑场景）—— 靠 ``overwrite_identity`` 二选一；
* 删包必须删**整个版本目录**，只删 YAML 会留下孤儿 .bin；
* 改厂商名是搬目录 + 改 id，不是只改一个字符串 —— 漏了搬目录，
  下次入库会新建一个同名厂商目录，仓库里出现两个"同一家厂商"。

每条用例都用 ``tmp_path``，不碰 ``_fixture/``（``save()`` 只在原文件存在时备份，
写完回滚不了）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from firmware_manager.config import Settings
from firmware_manager.errors import ManifestSchemaError
from firmware_manager.firmware_repo import (
    FirmwareDraft,
    FirmwareRepository,
    apply_vendor_defaults,
    delete_package,
    describe_packages,
    list_vendors,
    publish,
    refresh_index,
    rename_vendor,
    repo_report,
)

pytestmark = pytest.mark.failure_scenario


# ---------------------------------------------------------------------- #
# 夹具：一个只有一个固件包的迷你仓库（沿用 test_toolbox 的口径）
# ---------------------------------------------------------------------- #
def _tiny_repo(tmp_path: Path) -> Path:
    root = tmp_path / "fw"
    target = root / "raid" / "acme" / "X100" / "1.0.0"
    target.mkdir(parents=True)
    image = target / "x100-1.0.0.bin"
    image.write_bytes(b"\x00" * 64)

    manifest = {
        "manifest_version": 1,
        "id": "acme-X100-1.0.0",
        "vendor": "acme",
        "device_type": "raid",
        "adapter": "MockAdapter",
        "identity": {"pci": [{"vendor": "1abc", "device": "00e6"}], "models": ["X100"]},
        "target_version": "1.0.0",
        "version": {"field": "FW Package", "regex": r"FW Package\s+([0-9.]+)"},
        "firmware": {"file": image.name, "sha256": "0" * 64},
        "upgrade": {"tool": "acmecli", "min_tool_version": "1.0.0"},
        "verify": {"expected_version": "1.0.0"},
        "rollback": {"supported": False, "rollback_class": "C"},
    }
    (target / "manifest.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    # tiny repo 的 sha256 是占位值，integrity_check 必然不过 —— 这里只做索引登记，
    # 真正要校验完整性的用例会重算哈希（见 _fix_sha）。
    refresh_index(root)
    return root


def _fix_sha(root: Path) -> None:
    """把 firmware.sha256 / verify 抹平成真实值，让 integrity_check 能过。"""
    from firmware_manager.hashing import sha256_file

    for path in root.rglob("manifest.yaml"):
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        image = path.parent / payload["firmware"]["file"]
        payload["firmware"]["sha256"] = sha256_file(image)
        path.write_text(
            yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
    refresh_index(root)


def _draft(**kwargs) -> FirmwareDraft:
    defaults = {"vendor": "Acme", "device_type": "raid", "model": "X100", "version": "1.0.0"}
    defaults.update(kwargs)
    return FirmwareDraft(**defaults)


# ---------------------------------------------------------------------- #
# describe_packages
# ---------------------------------------------------------------------- #
def test_describe_packages_exposes_editable_fields(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    packages = describe_packages(root)

    assert len(packages) == 1
    package = packages[0]
    assert package.vendor == "acme"
    assert package.model == "X100"
    assert package.pci_vendor == "1abc"
    assert package.tool == "acmecli"
    assert package.rollback_supported is False
    assert package.manifest_path.is_file()
    assert package.package_dir == package.manifest_path.parent


def test_describe_packages_refuses_unknown_root(tmp_path: Path) -> None:
    with pytest.raises(ManifestSchemaError, match="固件仓库目录不存在"):
        describe_packages(tmp_path / "nope")


# ---------------------------------------------------------------------- #
# publish：改已有固件
# ---------------------------------------------------------------------- #
def test_publish_without_image_keeps_image_and_applies_new_identity(tmp_path: Path) -> None:
    """「只改元信息」：镜像不动，PCI / Adapter / 工具名按表单生效。"""
    root = _tiny_repo(tmp_path)

    result = publish(
        root,
        _draft(
            adapter="MockAdapter",
            tool="acmecli2",
            pci_vendor="1fff",
            pci_device="00e7",
            overwrite_identity=True,
        ),
    )
    # 夹具里的 sha256 是占位值，integrity_check 必然不过 —— 这条只验 manifest 内容
    manifest = yaml.safe_load(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["firmware"]["file"] == "x100-1.0.0.bin"  # 镜像没被换
    assert manifest["identity"]["pci"][0] == {"vendor": "1fff", "device": "00e7"}
    assert manifest["upgrade"]["tool"] == "acmecli2"


def test_publish_without_image_and_no_existing_package_is_rejected(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    with pytest.raises(ManifestSchemaError, match="没有提供固件镜像"):
        publish(root, _draft(model="X900", version="9.9.9"))


def test_publish_still_keeps_tuned_identity_by_default(tmp_path: Path) -> None:
    """默认（不传 overwrite_identity）= 换镜像，人工填的 PCI 必须原样保留。"""
    root = _tiny_repo(tmp_path)
    image = tmp_path / "x100-1.0.0-new.bin"
    image.write_bytes(b"\x02" * 64)

    result = publish(root, _draft(bin_path=image, adapter="", tool=""))
    manifest = yaml.safe_load(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["identity"]["pci"][0] == {"vendor": "1abc", "device": "00e6"}
    assert manifest["firmware"]["file"] == "x100-1.0.0-new.bin"


def test_publish_without_image_and_missing_registered_image_is_rejected(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    manifest_path = next(root.rglob("manifest.yaml"))
    (manifest_path.parent / "x100-1.0.0.bin").unlink()

    with pytest.raises(ManifestSchemaError, match="登记的镜像缺失"):
        publish(root, _draft(overwrite_identity=True))


# ---------------------------------------------------------------------- #
# delete_package
# ---------------------------------------------------------------------- #
def test_delete_package_removes_whole_version_dir_and_refreshes_index(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    _fix_sha(root)
    second = tmp_path / "b.bin"
    second.write_bytes(b"\x07" * 32)
    publish(root, _draft(model="X200", version="2.0.0", bin_path=second, adapter="MockAdapter"))

    victim = describe_packages(root)[0]
    result = delete_package(root, victim.manifest_path)

    assert result.ok, result.integrity_message
    assert not victim.package_dir.exists()  # 整个版本目录都没了
    remaining = describe_packages(root)
    assert [item.model for item in remaining] == ["X200"]
    assert repo_report(root)["integrity_ok"] is True


def test_delete_last_package_drops_the_index(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    result = delete_package(root, describe_packages(root)[0].manifest_path)

    assert result.ok
    assert not (root / "MANIFESTS.sha256").exists()
    assert "仓库已空" in result.integrity_message


def test_delete_package_refuses_paths_outside_repo(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    outside = tmp_path / "elsewhere" / "manifest.yaml"
    outside.parent.mkdir()
    outside.write_text("id: x\n", encoding="utf-8")

    with pytest.raises(ManifestSchemaError, match="不在仓库内"):
        delete_package(root, outside)


# ---------------------------------------------------------------------- #
# 厂商级维护
# ---------------------------------------------------------------------- #
def test_list_vendors_aggregates_packages(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    vendors = list_vendors(root)

    assert len(vendors) == 1
    assert vendors[0].vendor == "acme"
    assert vendors[0].firmware_count == 1
    assert vendors[0].adapters == ("MockAdapter",)
    assert vendors[0].tools == ("acmecli",)


def test_rename_vendor_moves_dir_and_rewrites_id(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    result = rename_vendor(root, "acme", "Acme-New")

    assert result.changed
    assert not (root / "raid" / "acme").exists()
    moved = root / "raid" / "acme-new"
    assert (moved / "X100" / "1.0.0" / "manifest.yaml").is_file()

    manifest = yaml.safe_load(
        (moved / "X100" / "1.0.0" / "manifest.yaml").read_text(encoding="utf-8")
    )
    assert manifest["vendor"] == "acme-new"
    assert manifest["id"] == "acme-new-X100-1.0.0"
    # adapter 是代码里的类名，改名时**不能**被顺手改掉
    assert manifest["adapter"] == "MockAdapter"
    assert describe_packages(root)[0].vendor == "acme-new"


def test_rename_vendor_refuses_to_overwrite_existing(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    other = root / "raid" / "acme-new"
    other.mkdir(parents=True)

    with pytest.raises(ManifestSchemaError, match="目标厂商目录已存在"):
        rename_vendor(root, "acme", "Acme-New")


def test_rename_vendor_rejects_unknown_vendor(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    with pytest.raises(ManifestSchemaError, match="没有厂商"):
        rename_vendor(root, "nocorp", "nocorp2")


def test_apply_vendor_defaults_changes_tool_and_adapter(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    _fix_sha(root)
    result = apply_vendor_defaults(root, "acme", tool="acmecli3", adapter="MockAdapter")

    assert result.ok, result.integrity_message
    manifest = yaml.safe_load(next(root.rglob("manifest.yaml")).read_text(encoding="utf-8"))
    assert manifest["upgrade"]["tool"] == "acmecli3"
    assert manifest["adapter"] == "MockAdapter"
    assert list_vendors(root)[0].tools == ("acmecli3",)


def test_apply_vendor_defaults_needs_something_to_change(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    with pytest.raises(ManifestSchemaError, match="至少要给"):
        apply_vendor_defaults(root, "acme")


# ---------------------------------------------------------------------- #
# 原子写：索引写到一半崩溃不产生半截文件（P2）
# ---------------------------------------------------------------------- #
def _two_package_repo(tmp_path: Path) -> Path:
    """两个固件包的仓库：删掉其中一个才会触发"重写索引"（只剩一项就直接删清单）。"""
    root = _tiny_repo(tmp_path)
    second = tmp_path / "x200.bin"
    second.write_bytes(b"\x05" * 48)
    publish(root, _draft(model="X200", version="2.0.0", bin_path=second, adapter="MockAdapter"))
    return root


def test_interrupted_index_write_keeps_the_old_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写索引途中崩溃：旧索引必须原样还在，且不留 .tmp 残骸。

    注入点在 ``atomic_io._write_text``（真正往临时文件写内容的那一步）：它抛错时，
    原子写要清掉临时文件、绝不碰目标文件。旧实现用普通 ``write_text``，此时目标文件
    已被截断成半截 —— 下次加载整仓拒载。
    """
    root = _two_package_repo(tmp_path)
    index = root / "MANIFESTS.sha256"
    before = index.read_bytes()
    # 删掉一个已登记的 manifest：prune_missing 会重写索引（还剩一项，不会整份删掉）
    next(root.rglob("manifest.yaml")).unlink()

    from firmware_manager import atomic_io

    def boom(stream, content):
        stream.write(content[:8])
        stream.flush()
        raise RuntimeError("simulated crash mid-write")

    monkeypatch.setattr(atomic_io, "_write_text", boom)

    repo = FirmwareRepository(root, settings=Settings())
    with pytest.raises(RuntimeError, match="simulated crash"):
        repo.heal_index()

    assert index.read_bytes() == before, "写入中断后索引被改成了半截内容"
    leftovers = [item for item in root.iterdir() if item.name.endswith(".tmp")]
    assert leftovers == [], f"原子写失败留下了临时文件残骸：{leftovers}"


# ---------------------------------------------------------------------- #
# publish：Schema 校验失败不留目录（P2）
# ---------------------------------------------------------------------- #
def test_publish_schema_failure_leaves_no_directory(tmp_path: Path) -> None:
    """校验不过时一个字节都不该落盘：不留"有 bin 没 manifest"的目录。

    那种目录最坏的地方是"静默"：下次同一版本入库时残留会被当成"镜像已在"，
    用户以为换了镜像，实际刷的还是旧的。
    """
    root = _tiny_repo(tmp_path)
    image = tmp_path / "x900-9.9.9.bin"
    image.write_bytes(b"\x03" * 32)

    with pytest.raises(ValidationError):
        publish(
            root,
            _draft(model="X900", version="9.9.9", bin_path=image, risk_level="bogus"),
        )

    assert not (root / "raid" / "acme" / "X900").exists(), "校验失败却建出了版本目录"
    assert not list(root.rglob("x900-9.9.9.bin")), "校验失败却把镜像拷进了仓库"


# ---------------------------------------------------------------------- #
# rename_vendor：第 2 个 rename 失败时第 1 个被回滚（P2）
# ---------------------------------------------------------------------- #
def _two_type_repo(tmp_path: Path) -> Path:
    """同一厂商横跨两个设备类型（raid / nic）→ 改名会产生 2 个 rename。"""
    root = _tiny_repo(tmp_path)
    version_dir = root / "nic" / "acme" / "Y200" / "1.0.0"
    version_dir.mkdir(parents=True)
    image = version_dir / "y200-1.0.0.bin"
    image.write_bytes(b"\x09" * 32)
    manifest = {
        "manifest_version": 1,
        "id": "acme-Y200-1.0.0",
        "vendor": "acme",
        "device_type": "nic",
        "adapter": "MockAdapter",
        "identity": {"pci": [{"vendor": "1abc", "device": "00e8"}], "models": ["Y200"]},
        "target_version": "1.0.0",
        "version": {"field": "FW Package", "regex": r"FW Package\s+([0-9.]+)"},
        "firmware": {"file": image.name, "sha256": "0" * 64},
        "upgrade": {"tool": "acmecli", "min_tool_version": "1.0.0"},
        "verify": {"expected_version": "1.0.0"},
        "rollback": {"supported": False, "rollback_class": "C"},
    }
    (version_dir / "manifest.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    refresh_index(root)
    return root


def test_rename_vendor_rolls_back_when_a_later_move_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """搬到第 2 个目录失败：第 1 个已生效的 rename 必须被搬回去。

    不回滚的话，索引仍指着旧路径，自愈会把旧条目当 missing 剔除、新路径当未登记
    → 整仓拒载。用例按 describe_packages 的排序（型号 X100 < Y200）让 raid/acme
    先搬成功、nic/acme 再失败。
    """
    root = _two_type_repo(tmp_path)
    real_rename = Path.rename
    failing = root / "nic" / "acme"

    def flaky(self: Path, target):
        if Path(self) == failing:
            raise OSError("simulated rename failure")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky)

    with pytest.raises(ManifestSchemaError, match="搬移厂商目录失败"):
        rename_vendor(root, "acme", "Acme-New")

    # 第 1 个已生效的搬移被回滚：目录仍在原位、改名后的目录不存在
    restored = root / "raid" / "acme" / "X100" / "1.0.0" / "manifest.yaml"
    assert restored.is_file(), "第 1 个 rename 没有被回滚"
    assert not (root / "raid" / "acme-new").exists()
    # 内容一个字都没改（改名后的文本重写只发生在全部 rename 成功之后）
    payload = yaml.safe_load(restored.read_text(encoding="utf-8"))
    assert payload["vendor"] == "acme"
    # 第 2 个目录原样未动
    assert (root / "nic" / "acme" / "Y200" / "1.0.0" / "manifest.yaml").is_file()
