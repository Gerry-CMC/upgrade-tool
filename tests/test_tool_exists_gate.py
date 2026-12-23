"""厂商工具只判"存在且可用"，**不判版本**（用户口径，2026-09-30）。

现场原话::

    工具版本不做判断，只要存在、可用即可

改动前的事实是：**两个门禁都是断的，而代码看上去像是有**。

* ``BroadcomRAIDAdapter.check_tool_version`` / ``LinkdataRAIDAdapter.check_tool_version``
  写好了比对逻辑，但**全仓零调用**；
* ``core/preflight/checks.py`` 的 :data:`PREFLIGHT_ITEMS` 里声明了
  ``PreflightItem("tool_min_version", TOOL_VERSION_TOO_LOW, HARD)``，
  而 :meth:`PreflightEngine._upgrade_checks` 里**没有**对应的 ``_Fn`` ——
  声明了却不跑，比不声明更坏：它让人以为"工具太旧会被拦"。

于是本次按口径把"版本"这一维彻底停用（注释保留，不删），并把**真正该有的那条**
—— ``tool_exists`` —— 接到预检上。``min_tool_version`` 降级为纯记录字段。

负向验证：把 ``_Fn("tool_min_version", …)`` 加回 ``_upgrade_checks``，
``test_tool_min_version_is_not_wired`` 变红；把 ``_Fn("tool_exists", …)`` 删掉，
``test_tool_exists_is_wired`` 变红；给任一 Adapter 恢复 ``check_tool_version``，
``test_adapters_no_longer_expose_a_tool_version_gate`` 变红。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter
from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import ErrorCode
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.preflight.checks import PREFLIGHT_ITEMS, PreflightEngine

pytestmark = pytest.mark.failure_scenario

_ADAPTERS_ROOT = Path(__file__).resolve().parents[1] / "firmware_manager"


def _check_names() -> list[str]:
    """预检**真正会跑**的检查项名（顺序即报告输出顺序）。

    只构造闭包、不调用，所以这些入参可以为 ``None``。
    """
    engine = PreflightEngine(settings=Settings())
    checks = engine._upgrade_checks(
        host=None, device=None, task=None, entry=None, firmware=None
    )
    return [check.item.name for check in checks]


# ---------------------------------------------------------------------- #
# 1. 该有的接上了
# ---------------------------------------------------------------------- #
def test_tool_exists_is_wired() -> None:
    """``tool_exists`` 必须真的在预检序列里 —— 声明了不接线等于没有。"""
    assert "tool_exists" in _check_names()


def test_tool_exists_blocks_when_the_tool_is_missing() -> None:
    """工具不在目标机上 → 直接把 ``detect()`` 的结论（``TOOL_MISSING``）报上去。"""
    blocked = AdapterResult.blocked(ErrorCode.TOOL_MISSING, "厂商工具 ps3cli 不可用")

    class _NoTool:
        def detect(self) -> AdapterResult:
            return blocked

    assert PreflightEngine._check_tool_exists(_NoTool()) is blocked


def test_tool_exists_stays_silent_without_an_adapter() -> None:
    """拿不到 Adapter 时不判定（既不伪造通过、也不伪造失败）。"""
    assert PreflightEngine._check_tool_exists(None) is None
    assert PreflightEngine._check_tool_exists(object()) is None


# ---------------------------------------------------------------------- #
# 2. 不该有的确实没了
# ---------------------------------------------------------------------- #
def test_tool_min_version_is_not_wired() -> None:
    """版本下限不参与判定：既不在执行序列里，也不在声明表里。"""
    assert "tool_min_version" not in _check_names()
    assert "tool_min_version" not in {item.name for item in PREFLIGHT_ITEMS}


def test_adapters_no_longer_expose_a_tool_version_gate() -> None:
    """两个 RAID Adapter 上的 ``check_tool_version`` 必须保持停用状态。"""
    for adapter_cls in (LinkdataRAIDAdapter, BroadcomRAIDAdapter):
        assert not hasattr(adapter_cls, "check_tool_version"), (
            f"{adapter_cls.__name__}.check_tool_version 又回来了 —— "
            "工具版本不参与判定（2026-09-30 口径）"
        )


def test_no_live_code_calls_a_tool_version_gate() -> None:
    """AST 判据：整个包里不存在**活的** ``check_tool_version`` 引用。

    比 grep 可靠 —— 注释掉的实现与 docstring 里的说明都不会进 AST。
    """
    offenders: list[str] = []
    for path in _ADAPTERS_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)
            if name == "check_tool_version":
                offenders.append(f"{path.relative_to(_ADAPTERS_ROOT)}:{node.lineno}")

    assert offenders == [], f"仍有活的工具版本门禁调用：{offenders}"


# ---------------------------------------------------------------------- #
# 3. ``min_tool_version`` 降级为记录字段
# ---------------------------------------------------------------------- #
def _manifest_payload(**upgrade_overrides: object) -> dict[str, object]:
    upgrade: dict[str, object] = {"tool": "ps3cli", "params": {}}
    upgrade.update(upgrade_overrides)
    return {
        "manifest_version": 1,
        "id": "linkdata-2230-18i-2.10.0.7",
        "vendor": "Linkdata",
        "device_type": "hba",
        "adapter": "LinkdataRAIDAdapter",
        "identity": {"pci": [{"vendor": "1ff2", "device": "20a2"}]},
        "target_version": "2.10.0.7",
        "version": {"field": "FW Package", "regex": r"FW Package\s+([0-9.]+)"},
        "firmware": {"file": "firmware/2230-18i.bin", "sha256": "a" * 64},
        "upgrade": upgrade,
        "verify": {"expected_version": "2.10.0.7"},
        "rollback": {"supported": False},
        "reboot_required": False,
        "risk_level": "high",
    }


def test_min_tool_version_may_be_omitted() -> None:
    """不再要求必填 —— 它已经不影响任何判定，缺省即 ``1.0.0``。"""
    manifest = FirmwareManifest.model_validate(_manifest_payload())

    assert manifest.upgrade.min_tool_version == "1.0.0"


def test_an_absurd_min_tool_version_is_harmless() -> None:
    """写一个荒唐的下限也**不阻断**任何东西 —— 它只是记录。

    这一条正是"版本不参与判定"的可执行表述：把旧口径接回来，本用例立刻变红。
    """
    manifest = FirmwareManifest.model_validate(_manifest_payload(min_tool_version="99.0"))

    assert manifest.upgrade.min_tool_version == "99.0"
    assert "tool_min_version" not in _check_names()
