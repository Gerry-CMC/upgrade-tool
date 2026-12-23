"""§28 固件仓库：路径解析与完整性清单（§10.1 / §10.2 强化 ② / §18）。

**回归的两类真实坑**：

1. ``firmware.file`` 是**相对 manifest 所在目录**解析的，且禁止绝对路径与 ``..`` 上跳。
   这直接决定仓库怎么摆：回滚用的旧版本镜像必须放在目标版本 manifest 的
   **同目录（或子目录）**，不能靠 ``../../6.14/x.bin`` 指回另一个版本目录。
2. ``MANIFESTS.sha256`` 里的路径必须**相对仓库根且不带 ``./`` 前缀**。
   ``find . -name manifest.yaml -exec sha256sum {} \\;`` 写出来的行带 ``./``，
   会被判"未登记"，症状是**整仓拒绝加载**（而不是某一项失败），极难定位。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from firmware_manager.config import Settings
from firmware_manager.errors import ManifestSchemaError
from firmware_manager.firmware_repo.manifest_index import ManifestIndexValidator
from firmware_manager.firmware_repo.repository import FirmwareRepository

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
target_version: "2.10.0.6"
version:
  field: "FW Package"
  regex: "FW Package\\\\s+([0-9]+\\\\.[0-9]+)"
firmware:
  file: {firmware_file}
  sha256: "{fw_sha}"
upgrade:
  tool: storcli64
  min_tool_version: "007.1005"
verify:
  expected_version: "2.10.0.6"
rollback:
  supported: false
  rollback_class: C
"""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_repo(root: Path, *, firmware_file: str, image_rel: str = "x.bin") -> Path:
    """在 ``root`` 下建一个四层示例仓库，返回 manifest 所在目录。"""
    version_dir = root / "raid" / "broadcom" / "9560-16i" / "2.10.0.6"
    version_dir.mkdir(parents=True)
    image = version_dir / image_rel
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"FIRMWARE-IMAGE")
    fw_sha = _sha256(image.read_bytes())

    manifest = version_dir / "manifest.yaml"
    manifest.write_text(
        _MANIFEST.format(
            identifier="broadcom-9560-16i-2.10.0.6", firmware_file=firmware_file, fw_sha=fw_sha
        ),
        encoding="utf-8",
    )
    (root / "MANIFESTS.sha256").write_text(
        ManifestIndexValidator.build_index(root), encoding="utf-8"
    )
    return version_dir


def test_firmware_file_is_relative_to_manifest_dir(tmp_path: Path) -> None:
    """同目录 / 子目录都能解析到，落点与 manifest 同枝。"""
    version_dir = _build_repo(tmp_path, firmware_file="x.bin")
    repo = FirmwareRepository(tmp_path, settings=Settings())

    (manifest,) = repo.load_all()
    assert repo.locate(manifest) == version_dir / "x.bin"


def test_parent_escape_is_rejected(tmp_path: Path) -> None:
    """``..`` 上跳 → 直接拒绝（§18 路径穿越防护），而不是静默拼出仓库外的路径。"""
    _build_repo(tmp_path, firmware_file="../../../../6.14/x.bin")
    repo = FirmwareRepository(tmp_path, settings=Settings())

    (manifest,) = repo.load_all()
    with pytest.raises(ManifestSchemaError, match=r"\.\."):
        repo.locate(manifest)


def test_absolute_path_is_rejected(tmp_path: Path) -> None:
    _build_repo(tmp_path, firmware_file="/etc/passwd")
    repo = FirmwareRepository(tmp_path, settings=Settings())

    (manifest,) = repo.load_all()
    with pytest.raises(ManifestSchemaError):
        repo.locate(manifest)


def test_index_paths_have_no_dot_slash_prefix(tmp_path: Path) -> None:
    """脚本生成的清单：相对仓库根、不带 ``./``，可被 ``is_registered`` 认出来。"""
    version_dir = _build_repo(tmp_path, firmware_file="x.bin")
    validator = ManifestIndexValidator(tmp_path)

    for line in validator.build_index(tmp_path).splitlines():
        path_part = line.split("  ", 1)[1]
        assert not path_part.startswith("./")
    assert validator.is_registered(version_dir / "manifest.yaml") is True


def test_dot_slash_prefixed_index_makes_repo_unloadable(tmp_path: Path) -> None:
    """``sha256sum ./xxx`` 写出的清单 → 整仓拒绝加载（这条症状必须能被一眼认出）。"""
    _build_repo(tmp_path, firmware_file="x.bin")
    index = tmp_path / "MANIFESTS.sha256"
    broken = "\n".join(
        f"{line.split('  ', 1)[0]}  ./{line.split('  ', 1)[1]}"
        for line in index.read_text().splitlines()
    )
    index.write_text(broken + "\n", encoding="utf-8")

    repo = FirmwareRepository(tmp_path, settings=Settings())
    with pytest.raises(ManifestSchemaError, match="未在"):
        repo.load_all()


def test_unregistered_manifest_is_rejected(tmp_path: Path) -> None:
    """往目录里塞一个 YAML 就能刷任意内容 —— 这道闸必须一直成立（§10.2）。"""
    _build_repo(tmp_path, firmware_file="x.bin")
    rogue = tmp_path / "raid" / "broadcom" / "9560-16i" / "9.99"
    rogue.mkdir(parents=True)
    (rogue / "manifest.yaml").write_text(
        _MANIFEST.format(
            identifier="rogue", firmware_file="x.bin", fw_sha=_sha256(b"FIRMWARE-IMAGE")
        ),
        encoding="utf-8",
    )

    repo = FirmwareRepository(tmp_path, settings=Settings())
    with pytest.raises(ManifestSchemaError, match="未在"):
        repo.load_all()
