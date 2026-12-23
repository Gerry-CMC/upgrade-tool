"""上传固件自动带上 products.yaml 的 ``pci_ids``（V1.15 · 2026-09-28 现场）。

现场根因：「导入固件镜像」向导不带 PCI —— 每个新版本的 ``identity.pci`` 恒为空，
同型号多版本只能按型号匹配，执行期全库比对必然多命中而阻断。
修复后 ``config/products.yaml`` 是 PCI 身份的**单一权威**：上传即写进
``manifest.identity.pci``，维护方只维护一份文件。

同时钉住两条兼容边界（错了会静默丢身份声明）：

* ``pci_ids`` 为空时，旧的 ``pci_vendor`` / ``pci_device`` 两段式仍然生效；
* 不合法的 ``pci_ids`` 条目跳过并记 warning —— 既不写进 manifest（过不了
  Schema 就是整仓拒绝加载），也不静默吞掉。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from firmware_manager.firmware_repo import FirmwareDraft, publish

pytestmark = pytest.mark.failure_scenario


def _publish(tmp_path: Path, **overrides):
    """走**真实** publish 链路（拷镜像 → 写 manifest → 刷索引 → 体检）。
    返回 ``(manifest_payload, result)``。"""
    root = tmp_path / "fw"
    root.mkdir(exist_ok=True)
    bin_path = tmp_path / "9440-8i-7.20.bin"
    bin_path.write_bytes(b"\x02" * 128)
    draft = FirmwareDraft(
        vendor="broadcom",
        device_type="raid",
        model="9440-8i",
        version="7.20",
        bin_path=bin_path,
        adapter="BroadcomRAIDAdapter",
        tool="storcli64",
        **overrides,
    )
    result = publish(root, draft)
    payload = yaml.safe_load(result.manifest_path.read_text(encoding="utf-8"))
    return payload, result


def test_pci_ids_from_products_are_written_into_manifest(tmp_path: Path) -> None:
    """四段式（含子系统）原样进 ``identity.pci`` —— 与 products.yaml 同一份数据。"""
    payload, result = _publish(tmp_path, pci_ids=("1000:10e2:1000:4010",))

    assert payload["identity"]["pci"] == [
        {"vendor": "1000", "device": "10e2", "subvendor": "1000", "subdevice": "4010"}
    ]
    assert result.integrity_ok, result.integrity_message  # 索引已随 manifest 刷新


def test_two_segment_pci_id_is_supported(tmp_path: Path) -> None:
    """两段式 ``vvvv:dddd``（无子系统）也要写入，不得只支持四段。"""
    payload, _result = _publish(tmp_path, pci_ids=("1000:10e2",))

    assert payload["identity"]["pci"] == [{"vendor": "1000", "device": "10e2"}]


def test_pci_ids_take_precedence_over_legacy_pair(tmp_path: Path) -> None:
    """``pci_ids`` 非空时优先（产品表是单一权威），旧字段被忽略且不产生警告冲突。"""
    payload, result = _publish(
        tmp_path,
        pci_ids=("1000:10e2:1000:4010",),
        pci_vendor="9999",
        pci_device="ffff",
    )

    assert payload["identity"]["pci"][0]["vendor"] == "1000"
    assert not [w for w in result.warnings if "PCI" in w], result.warnings


def test_malformed_pci_id_is_skipped_with_warning(tmp_path: Path) -> None:
    """不合法条目：跳过 + 记 warning（宁可少声明，也不能写出过不了 Schema 的 manifest）。"""
    payload, result = _publish(tmp_path, pci_ids=("zz:zz", "1000:10e2"))

    assert payload["identity"]["pci"] == [{"vendor": "1000", "device": "10e2"}]
    assert any("不合法" in w for w in result.warnings), result.warnings
    # 合法那条仍然生效 → 不再追加"未填 PCI"的兜底警告
    assert not any("未填 PCI" in w for w in result.warnings), result.warnings


def test_legacy_pci_vendor_device_pair_still_works(tmp_path: Path) -> None:
    """向后兼容：CLI / tools 脚本仍按 ``pci_vendor`` / ``pci_device`` 传。"""
    payload, _result = _publish(tmp_path, pci_vendor="1000", pci_device="10e2")

    assert payload["identity"]["pci"] == [{"vendor": "1000", "device": "10e2"}]


def test_no_pci_anywhere_keeps_the_old_warning(tmp_path: Path) -> None:
    """什么都没给：维持原警告文案（只按型号匹配的提示不能消失）。"""
    _payload, result = _publish(tmp_path)

    assert any("未填 PCI" in w for w in result.warnings), result.warnings
