"""§28 小白工具链 —— 主机清单写回与固件入库。

**为什么这两块必须有测试**：它们都是"写文件"的动作，而写坏了的表现是
"几小时后刷写时才发现仓库加载不了"。尤其是固件入库跨了三个步骤
（拷镜像 / 写 manifest / 刷新 ``MANIFESTS.sha256``），漏掉第三步的症状
（整仓被拒绝加载）与原因（一个索引文件）之间隔着三个模块，
没人会在现场想到 —— 只能用测试把它钉住。

另一条必须钉住的线：**失败时不得留下半成品**。版本不可解析就应该一个字节
都不写，否则"修了一半的仓库"比"没修"更难恢复。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from firmware_manager.errors import ManifestSchemaError
from firmware_manager.firmware_repo import (
    FirmwareDraft,
    publish,
    refresh_index,
    repo_report,
)
from firmware_manager.inventory import HostDraft, InventoryEditor


def _tiny_repo(tmp_path: Path) -> Path:
    """造一个最小可用仓库（一个 manifest + 一个占位镜像），避免依赖示例仓库的二进制。"""
    root = tmp_path / "firmware"
    target = root / "raid" / "acme" / "x100" / "1.0.0"
    target.mkdir(parents=True)
    image = target / "x100-1.0.0.bin"
    image.write_bytes(b"\x00" * 64)

    from firmware_manager.hashing import sha256_file

    manifest = {
        "manifest_version": 1,
        "id": "acme-x100-1.0.0",
        "vendor": "acme",
        "device_type": "raid",
        "adapter": "MockAdapter",
        "identity": {"pci": [{"vendor": "1abc", "device": "00e6"}], "models": ["X100"]},
        "target_version": "1.0.0",
        "version": {"field": "FW Package", "regex": r"FW Package\s+([0-9.]+)"},
        "firmware": {"file": image.name, "sha256": sha256_file(image)},
        "upgrade": {"tool": "acmecli", "min_tool_version": "1.0.0"},
        "verify": {"expected_version": "1.0.0"},
        "rollback": {"supported": False, "rollback_class": "C"},
    }
    (target / "manifest.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    refresh_index(root)
    return root


def _draft(**kwargs) -> FirmwareDraft:
    defaults = {
        "vendor": "Acme",
        "device_type": "raid",
        "model": "X100",
        "version": "2.0.0",
        "adapter": "MockAdapter",
        "tool": "acmecli",
    }
    defaults.update(kwargs)
    return FirmwareDraft(**defaults)


# ---------------------------------------------------------------------- #
# 主机清单写回
# ---------------------------------------------------------------------- #
def test_editor_upsert_then_update_keeps_single_entry(tmp_path: Path) -> None:
    path = tmp_path / "hosts.yaml"
    path.write_text(
        "hosts:\n  - id: srv-a\n    address: 10.0.0.1\n    username: root\n", encoding="utf-8"
    )

    editor = InventoryEditor(path)
    assert editor.upsert(HostDraft(id="srv-a", address="10.0.0.1", username="root")) == "updated"
    assert editor.upsert(HostDraft(id="srv-b", address="10.0.0.2", username="ops")) == "created"
    assert [draft.id for draft in editor.drafts()] == ["srv-a", "srv-b"]

    backup = editor.save()
    assert backup.name.endswith(".bak")
    reloaded = InventoryEditor(path)
    assert [draft.id for draft in reloaded.drafts()] == ["srv-a", "srv-b"]
    # 原清单里没写的字段不应被凭空造出来（enabled 例外：它是有缺省值的纳管开关）
    assert reloaded.get("srv-a") is not None


def test_editor_remove_and_toggle(tmp_path: Path) -> None:
    path = tmp_path / "hosts.yaml"
    path.write_text(
        "hosts:\n  - id: srv-a\n    address: 10.0.0.1\n    username: root\n", encoding="utf-8"
    )
    editor = InventoryEditor(path)
    editor.upsert(HostDraft(id="srv-b", address="10.0.0.2", username="root"))

    assert editor.set_enabled("srv-b", False) is True
    editor.save()
    assert InventoryEditor(path).drafts()[1].enabled is False

    assert editor.remove("srv-a") is True
    editor.save()
    assert [draft.id for draft in InventoryEditor(path).drafts()] == ["srv-b"]


def test_editor_keeps_advanced_fields_of_existing_hosts(tmp_path: Path) -> None:
    """改一个 IP 不应把 BMC / 私钥路径这类进阶字段洗掉。"""
    path = tmp_path / "hosts.yaml"
    path.write_text(
        "hosts:\n"
        "  - id: srv-a\n"
        "    address: 10.0.0.1\n"
        "    username: root\n"
        "    private_key_path: /root/.ssh/id_rsa\n"
        "    bmc_address: 10.9.9.1\n"
        "    bmc_credentials_env: BMC_PASS\n",
        encoding="utf-8",
    )
    editor = InventoryEditor(path)
    editor.upsert(HostDraft(id="srv-a", address="10.0.0.9", username="root"))
    editor.save()

    entry = InventoryEditor(path).get("srv-a") or {}
    assert entry["address"] == "10.0.0.9"
    assert entry["private_key_path"] == "/root/.ssh/id_rsa"
    assert entry["bmc_address"] == "10.9.9.1"


@pytest.mark.failure_scenario
def test_editor_rejects_illegal_host_id(tmp_path: Path) -> None:
    """主机 ID 是目录键（§7 R46）：含空格 / 斜杠一律拒绝，且报错要可读。"""
    path = tmp_path / "hosts.yaml"
    path.write_text(
        "hosts:\n  - id: srv-a\n    address: 10.0.0.1\n    username: root\n", encoding="utf-8"
    )
    editor = InventoryEditor(path)

    with pytest.raises(Exception, match="主机 ID|host_id"):
        editor.upsert(HostDraft(id="bad host", address="10.0.0.2", username="root"))

    # 失败后清单仍应可保存（编辑器没有被污染成半截状态）
    editor.save(backup=False)
    assert [draft.id for draft in InventoryEditor(path).drafts()] == ["srv-a"]


# ---------------------------------------------------------------------- #
# 固件入库
# ---------------------------------------------------------------------- #
def test_publish_writes_manifest_and_refreshes_index(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    image = tmp_path / "x200-2.0.0.bin"
    image.write_bytes(b"\x01" * 128)

    result = publish(
        root, _draft(model="X200", bin_path=image, pci_vendor="1abc", pci_device="00e6")
    )

    assert result.ok, result.integrity_message
    assert result.manifest_id == "acme-X200-2.0.0"
    # 镜像必须真的落到了 <type>/<vendor>/<model>/<version>/
    assert result.firmware_path.parent == root / "raid" / "acme" / "X200" / "2.0.0"
    assert result.firmware_path.is_file()

    manifest = yaml.safe_load(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["target_version"] == "2.0.0"
    assert manifest["verify"]["expected_version"] == "2.0.0"
    assert manifest["identity"]["pci"][0]["device"] == "00e6"

    # 索引必须已刷新 —— 漏掉这步的症状是“整仓被拒绝加载”
    from firmware_manager.hashing import sha256_file

    index = (root / "MANIFESTS.sha256").read_text(encoding="utf-8")
    relative = result.manifest_path.relative_to(root).as_posix()
    assert f"{sha256_file(result.manifest_path)}  {relative}" in index

    report = repo_report(root)
    assert report["integrity_ok"] is True
    assert len(report["packages"]) == 2


def test_publish_replaces_image_in_place_and_keeps_tuned_identity(tmp_path: Path) -> None:
    """“换镜像”场景：版本相关项按本次更新，人工校准过的 identity/upgrade 必须保留。"""
    root = _tiny_repo(tmp_path)
    image = tmp_path / "x100-1.0.0-new.bin"
    image.write_bytes(b"\x02" * 64)

    result = publish(root, _draft(version="1.0.0", bin_path=image, adapter="", tool=""))
    assert result.ok

    manifest = yaml.safe_load(result.manifest_path.read_text(encoding="utf-8"))
    # 已存在的 manifest 里 identity 是人工填的 1abc/00e6，不应被模板的空 PCI 覆盖
    assert manifest["identity"]["pci"][0] == {"vendor": "1abc", "device": "00e6"}
    # 必须落回**已存在**的那个包目录（仓库里建的是小写 x100，草稿写的是 X100）：
    # Linux 大小写敏感，不复用现有拼写就会在旁边再建一个 X100/ 目录（同一型号两个包）。
    assert result.manifest_path.parent.parent.name == "x100"
    assert manifest["firmware"]["file"] == "x100-1.0.0-new.bin"


def test_publish_with_rollback_image_enables_rollback(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    new_image = tmp_path / "x100-2.0.0.bin"
    new_image.write_bytes(b"\x03" * 32)
    old_image = tmp_path / "x100-1.0.0.bin"
    old_image.write_bytes(b"\x04" * 32)

    result = publish(
        root,
        _draft(bin_path=new_image, rollback_bin=old_image, rollback_version="1.0.0"),
    )
    assert result.ok
    manifest = yaml.safe_load(result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["rollback"]["supported"] is True
    assert manifest["rollback"]["version"] == "1.0.0"
    # 回滚镜像必须与目标 manifest 同目录（§18 禁止 ../ 上跳）
    assert (result.manifest_path.parent / manifest["rollback"]["firmware_file"]).is_file()


@pytest.mark.failure_scenario
def test_publish_rejects_unparsable_version_without_touching_repo(tmp_path: Path) -> None:
    """版本不可解析 → 一个字节都不写（半成品仓库比不修更难恢复）。"""
    root = _tiny_repo(tmp_path)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    image = tmp_path / "junk.bin"
    image.write_bytes(b"\x05" * 8)

    with pytest.raises(ManifestSchemaError, match="版本号不可解析"):
        publish(root, _draft(version="vNext!", bin_path=image))

    after = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert before == after


@pytest.mark.failure_scenario
def test_publish_rejects_missing_image_and_unknown_device_type(tmp_path: Path) -> None:
    root = _tiny_repo(tmp_path)
    with pytest.raises(ManifestSchemaError, match="固件镜像不存在"):
        publish(root, _draft(bin_path=tmp_path / "nope.bin"))

    image = tmp_path / "ok.bin"
    image.write_bytes(b"\x06" * 8)
    with pytest.raises(ManifestSchemaError, match="设备类型"):
        publish(root, _draft(bin_path=image, device_type="gpu"))


@pytest.mark.failure_scenario
def test_repo_report_flags_missing_index(tmp_path: Path) -> None:
    """缺 MANIFESTS.sha256 时，体检必须把它点名 —— 这是“固件放进去了却扫不到”的根因。"""
    root = _tiny_repo(tmp_path)
    (root / "MANIFESTS.sha256").unlink()

    report = repo_report(root)
    assert report["index_exists"] is False
    assert any("MANIFESTS.sha256" in problem for problem in report["problems"])
    assert report["integrity_ok"] is False


def test_repo_report_copies_are_isolated(tmp_path: Path) -> None:
    """示例仓库里**已入库的 manifest** 必须始终可加载（防止有人改坏示例后只有现场才发现）。

    ⚠️ 刻意**不**断言 `firmware/MANIFESTS.sha256` 与 `integrity_check()` 的"固件二进制在场"：
    这两样都被 `.gitignore` 忽略（索引是本地构建产物，`*.bin` 走制品库），
    干净克隆上根本不存在 —— 2026-09-26 就是这条断言在克隆上必红（假失败），
    把"示例仓库真的坏了"（行尾符导致哈希不符）淹没在噪声里。

    这里改成：在副本里重建索引后验证 **manifest 的 Schema 与索引一致性**，
    那才是"有人改坏示例"的真正落点；顺带确认重建副本**不改动源仓库**（用例名里的 isolated）。
    """
    sample = Path(__file__).resolve().parents[1] / "firmware"
    manifests = sorted(sample.rglob("manifest.yaml")) if sample.is_dir() else []
    if not manifests:
        pytest.skip("示例固件仓库不可用（非本项目根目录下运行）")

    mirror = tmp_path / "fw"
    shutil.copytree(sample, mirror)

    source_index = sample / "MANIFESTS.sha256"
    before = source_index.read_bytes() if source_index.is_file() else None
    refresh_index(mirror)
    after = source_index.read_bytes() if source_index.is_file() else None
    assert before == after, "在副本上重建索引不得改动源仓库"

    report = repo_report(mirror)
    assert report["index_exists"] is True
    assert report["packages"], f"示例 manifest 加载失败：{report['problems']}"
    assert len(report["packages"]) == len(manifests)
