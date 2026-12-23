"""CLI 参数层收敛与 --prime-tools 显性化（P1-12 / P1-13 / P1-14）。

P1-13 的实质不是"少几行代码"，而是**同一个 --include 在 plan 与 upgrade 上判若两人**：
文档形式 KEY=VAL[,VAL] 在 plan 上能过、在 upgrade 上直接报错。这里同时钉住"只有一份实现"
与"文档形式两边都过"。
"""

from __future__ import annotations

from types import SimpleNamespace

import click
import pytest

from firmware_manager.cli import plan as plan_module
from firmware_manager.cli import scan as scan_module
from firmware_manager.cli import upgrade as upgrade_module
from firmware_manager.cli.common import SCOPE_KEYS, load_selected_hosts, parse_scope


# ---------------------------------------------------------------------- #
# P1-13：只有一份实现
# ---------------------------------------------------------------------- #
def test_host_loader_is_one_shared_implementation() -> None:
    """plan / upgrade / scan 必须**引用同一个**函数对象，而不是各留一份同名副本。"""
    for module in (plan_module, upgrade_module, scan_module):
        assert module.load_selected_hosts is load_selected_hosts


def test_scope_parser_is_one_shared_implementation() -> None:
    assert plan_module.parse_scope is parse_scope
    assert upgrade_module.parse_scope is parse_scope


def test_parse_scope_accepts_documented_value_list() -> None:
    """KEY=VAL[,VAL] 是 --help 与 §11.3 的文档形式，逗号后的裸值续写上一个键。"""
    assert parse_scope(("vendor=A,B",), flag="--include") == ("vendor=A", "vendor=B")


def test_parse_scope_supports_multiple_keys_and_normalizes_case() -> None:
    assert parse_scope(("VENDOR=A,model=X",), flag="--include") == ("vendor=A", "model=X")
    assert parse_scope(("controller=c0",), flag="--exclude") == ("controller=c0",)


def test_parse_scope_rejects_unknown_key_empty_value_and_bare_value() -> None:
    with pytest.raises(click.UsageError):
        parse_scope(("bogus=X",), flag="--include")
    with pytest.raises(click.UsageError):
        parse_scope(("vendor=",), flag="--include")
    with pytest.raises(click.UsageError):
        parse_scope(("A,B",), flag="--include")


def test_scope_keys_cover_the_documented_set() -> None:
    assert (
        frozenset({"host", "device_type", "vendor", "model", "controller", "pci_address"})
        == SCOPE_KEYS
    )


def test_load_selected_hosts_merges_flags_and_file(tmp_path) -> None:
    path = tmp_path / "subset.txt"
    path.write_text("srv-c\n\n# 交接备注\nsrv-d  # 尾注\n", encoding="utf-8")

    assert load_selected_hosts(path, ("srv-a,srv-b",)) == ["srv-a", "srv-b", "srv-c", "srv-d"]
    assert load_selected_hosts(None, ("srv-a",)) == ["srv-a"]


def test_load_selected_hosts_rejects_missing_file(tmp_path) -> None:
    with pytest.raises(click.UsageError):
        load_selected_hosts(tmp_path / "nope.txt", ())


# ---------------------------------------------------------------------- #
# P1-14：--prime-tools 前置不全时必须开口
# ---------------------------------------------------------------------- #
def test_prime_tools_without_prerequisites_warns(
    monkeypatch, inventory_path, settings_path
) -> None:
    """缺 --firmware / --product 时不能静默跳过（用户会去查网络与权限，而真因是参数）。"""
    from click.testing import CliRunner

    # 本用例只验证"参数不全时的提示"，不碰真机：发现与聚合都替身掉。
    monkeypatch.setattr(scan_module, "_discover_all", lambda *a, **k: {})
    monkeypatch.setattr(scan_module, "_aggregate", lambda *a, **k: ([], [], []))

    result = CliRunner().invoke(
        scan_module.scan,
        ["-i", str(inventory_path), "--prime-tools", "--settings", str(settings_path)],
    )

    assert "--prime-tools 未执行" in result.output, result.output
    assert "--firmware" in result.output
    assert "--product" in result.output


# ---------------------------------------------------------------------- #
# P1-12：死分支 —— product_hint 不在设备身份键里
# ---------------------------------------------------------------------- #
def test_identity_keys_excludes_product_hint() -> None:
    """product_hint 是 Host / Manifest 上的辅助字段，设备永远报不出来。

    它留在身份键里时恒为 None，于是每个 NO_MATCH 的原因文案都会多一句"设备侧缺失身份
    字段：product_hint"，把排障引向一个设备上根本不存在的字段（P1-12）。
    """
    from firmware_manager.constants import ControllerMode
    from firmware_manager.core.matcher.matcher import Matcher

    device = SimpleNamespace(
        pci_vendor_id=None,
        pci_device_id=None,
        subsystem_vendor_id=None,
        subsystem_device_id=None,
        board_id=None,
        psid=None,
        model=None,
        controller_mode=ControllerMode.UNKNOWN,
        metadata={"controller_alias": "c0"},
    )

    keys = Matcher.identity_keys(device)

    assert "product_hint" not in keys
    assert keys["controller_mode"] is None
    assert len(keys) == 8, "身份键集合变了就要重新确认匹配级别与报告文案"
