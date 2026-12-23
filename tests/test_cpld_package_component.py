"""CPLD 包的入库组件（2026-10-16）—— `FirmwareDraft.component` 的三态与落盘。

运行期早就按 `manifest.component` 分区匹配 / 执行 / 校验，但**入库侧**没有组件字段，
于是界面产不出 `component: cpld` 的包，「CPLD 目标版本」列恒为空，现场只能手改 YAML。
本文件钉住三件事，每一件失效都会造成静默的错标：

1. 缺省（`None`）**不声明**：新建的固件包形状逐字不变（不凭空多出一个键）；
2. 显式 CPLD 才写 `component: cpld`，且 `describe_packages` 如实带出来；
3. `None` 改既有包时**沿用磁盘组件** —— 换个镜像不能把手写的 CPLD 包降级成固件。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from firmware_manager.constants import Component
from firmware_manager.firmware_repo import FirmwareDraft, describe_packages, publish

pytestmark = pytest.mark.failure_scenario

_VERSION = "1.0.0"
_MANIFEST = Path("raid") / "Linkdata" / "3260-10i" / _VERSION / "manifest.yaml"


def _draft(tmp_path: Path, *, component: Component | None = None) -> FirmwareDraft:
    image = tmp_path / "cpld-or-fw.bin"
    image.write_bytes(b"\x01" * 64)
    return FirmwareDraft(
        vendor="Linkdata",
        device_type="raid",
        model="3260-10i",
        version=_VERSION,
        bin_path=image,
        adapter="LinkdataRAIDAdapter",
        tool="ps3cli",
        target_subdir="raid/Linkdata/3260-10i",
        component=component,
    )


def _manifest(root: Path) -> dict:
    return yaml.safe_load((root / _MANIFEST).read_text(encoding="utf-8"))


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "fw"
    root.mkdir()
    return root


def test_default_draft_writes_no_component_key(tmp_path: Path) -> None:
    """不声明组件的调用方（tools / 既有测试）产出的包与今天逐字一致。"""
    root = _repo(tmp_path)
    publish(root, _draft(tmp_path))

    assert "component" not in _manifest(root)
    assert describe_packages(root)[0].component is Component.FIRMWARE


def test_cpld_package_records_component(tmp_path: Path) -> None:
    """显式 CPLD：manifest 落 `component: cpld`，说明头也改口径（别叫「固件清单」）。"""
    root = _repo(tmp_path)
    publish(root, _draft(tmp_path, component=Component.CPLD))

    assert _manifest(root)["component"] == "cpld"
    assert describe_packages(root)[0].component is Component.CPLD
    first_line = (root / _MANIFEST).read_text(encoding="utf-8").splitlines()[0]
    assert first_line == "# CPLD 清单（由 FirmwareManager 入库向导生成）"


def test_reupload_without_component_keeps_cpld(tmp_path: Path) -> None:
    """不传组件的调用方重传一个 CPLD 包，绝不能把它降级成固件包。

    这是"上传一个 CPLD 包、下次改个镜像 → 它悄悄从 CPLD 列消失"的防线。
    """
    root = _repo(tmp_path)
    publish(root, _draft(tmp_path, component=Component.CPLD))
    publish(root, _draft(tmp_path, component=None))

    assert _manifest(root)["component"] == "cpld"
    assert describe_packages(root)[0].component is Component.CPLD


def test_explicit_firmware_demotes_cpld_with_warning(tmp_path: Path) -> None:
    """显式改成固件是**允许**的，但必须经 warnings 说出来（不做静默降级）。"""
    root = _repo(tmp_path)
    publish(root, _draft(tmp_path, component=Component.CPLD))
    result = publish(root, _draft(tmp_path, component=Component.FIRMWARE))

    assert "component" not in _manifest(root)
    assert any("cpld" in item for item in result.warnings), result.warnings
