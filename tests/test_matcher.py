"""§28 Firmware Matcher —— 四态匹配 + §2.2 优先级级联。

四态（§11.1）：唯一命中 / 零命中 / 多命中歧义 / 不支持。
四态必须**全部**有独立用例：漏掉"多命中"会让平台在歧义时静默取一个，
漏掉"不支持"会让 NIC/IB 卡被误纳入刷写范围。

本文件同时回归两个已修复的真实缺陷（见 `_narrow_by_board` / `_narrow_by_model`）：
模型短名 vs 厂商全名、`board_ids` vs `psid` 的相容判定。
"""

from __future__ import annotations

import pytest

from firmware_manager.constants import ControllerMode, HealthStatus
from firmware_manager.core.matcher.matcher import Matcher, MatchOutcome
from firmware_manager.core.models.manifest import FirmwareManifest

pytestmark = pytest.mark.failure_scenario


def _manifest(
    *,
    identifier: str,
    vendor: str | None = "1000",
    device: str | None = "10e2",
    subvendor: str | None = None,
    subdevice: str | None = None,
    board_ids: tuple[str, ...] = (),
    psids: tuple[str, ...] = (),
    models: tuple[str, ...] = (),
    controller_modes: tuple[str, ...] = ("RAID",),
    product_hints: tuple[str, ...] = (),
) -> FirmwareManifest:
    """构造最小可用 Manifest（真实 Schema，走 pydantic 校验）。"""
    identity: dict[str, object] = {}
    if vendor is not None or device is not None:
        identity["pci"] = [{"vendor": vendor or "1000", "device": device or "10e2"}]
    if subvendor and subdevice:
        identity["pci"][0]["subvendor"] = subvendor  # type: ignore[index]
        identity["pci"][0]["subdevice"] = subdevice  # type: ignore[index]
    if board_ids:
        identity["board_ids"] = list(board_ids)
    if psids:
        identity["psids"] = list(psids)
    if models:
        identity["models"] = list(models)
    if controller_modes:
        identity["controller_modes"] = list(controller_modes)
    if product_hints:
        identity["product_hints"] = list(product_hints)

    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": identifier,
            "vendor": "broadcom",
            "device_type": "raid",
            "adapter": "MockAdapter",
            "identity": identity,
            "target_version": "2.10.0.6",
            "version": {"field": "FW Package", "regex": r"FW Package\s+([0-9]+\.[0-9]+)"},
            "firmware": {"file": f"firmware/{identifier}.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "storcli64", "min_tool_version": "007.1005"},
            "verify": {"expected_version": "2.10.0.6"},
            "rollback": {"supported": False, "rollback_class": "C"},
            "reboot_required": False,
            "risk_level": "medium",
        }
    )


# ---------------------------------------------------------------------- #
# 四态
# ---------------------------------------------------------------------- #
def test_unique_match(device_factory) -> None:
    """唯一命中 → `UNIQUE`，且必须给出具体 manifest。"""
    matcher = Matcher((_manifest(identifier="m1"),))
    result = matcher.match(device_factory())
    assert result.outcome is MatchOutcome.UNIQUE
    assert result.manifest is not None and result.manifest.id == "m1"
    assert len(result.candidates) == 1


def test_zero_match_reports_reason_pointing_at_root_cause(device_factory) -> None:
    """零命中 → `ZERO`，`reason` 指向"仓库不全/身份字段缺失"（§11.1）。"""
    matcher = Matcher((_manifest(identifier="m1", vendor="9999", device="ffff"),))
    result = matcher.match(device_factory())
    assert result.outcome is MatchOutcome.ZERO
    assert result.candidates == ()
    assert result.reason, "零命中必须给出可读原因（运维据此判断是补仓库还是补采集）"
    assert "NO_FIRMWARE_MATCH" in result.reason


def test_plan_action_hint_maps_outcome_to_plan_action(device_factory) -> None:
    """匹配层只给动作**建议**；版本比较（UPGRADE/SKIP/BLOCK）由 Planner 收敛（§11.1）。"""
    from firmware_manager.constants import PlanAction

    zero = Matcher((_manifest(identifier="m1", vendor="9999", device="ffff"),)).match(
        device_factory()
    )
    assert zero.plan_action_hint is PlanAction.NO_MATCH
    unsupported = Matcher((_manifest(identifier="m1"),)).match(device_factory(adapter=None))
    assert unsupported.plan_action_hint is PlanAction.UNSUPPORTED


def test_ambiguous_match_is_blocked_not_auto_picked(device_factory) -> None:
    """多命中 → 必须阻断，**禁止**自动选优/取高版本（§2.2 歧义即阻断）。"""
    from firmware_manager.constants import PlanAction

    matcher = Matcher((_manifest(identifier="m1"), _manifest(identifier="m2")))
    result = matcher.match(device_factory())
    assert result.outcome is MatchOutcome.AMBIGUOUS
    assert result.plan_action_hint is PlanAction.BLOCK
    # 候选要原样带出（人工消歧需要看到"是哪几个包重叠了"），
    # 但动作建议必须是 BLOCK —— 调用方不得从中挑一个用了。
    assert len(result.candidates) == 2, "歧义时须带出全部重叠候选供人工消歧"
    assert result.reason


def test_empty_repository_is_zero_match_not_crash(device_factory) -> None:
    matcher = Matcher(())
    result = matcher.match(device_factory())
    assert result.outcome is MatchOutcome.ZERO


# ---------------------------------------------------------------------- #
# §2.2 优先级级联
# ---------------------------------------------------------------------- #
def test_cascade_narrows_by_pci_device_id(device_factory) -> None:
    """PCI Device ID 不同即被剔除（第 2 级）。"""
    matcher = Matcher(
        (
            _manifest(identifier="match", device="10e2"),
            _manifest(identifier="other", device="00e6"),
        )
    )
    result = matcher.match(device_factory())
    assert result.outcome is MatchOutcome.UNIQUE
    assert result.manifest.id == "match"


def test_cascade_narrows_by_subsystem_id(device_factory) -> None:
    """第 3 级 Subsystem ID：设备报出且与声明不符时剔除。"""
    matcher = Matcher(
        (
            _manifest(identifier="m1", subvendor="1000", subdevice="4500"),
            _manifest(identifier="m2", subvendor="1000", subdevice="4600"),
        )
    )
    device = device_factory().model_copy(
        update={"subsystem_vendor_id": "1000", "subsystem_device_id": "4500"}
    )
    result = matcher.match(device)
    assert result.outcome is MatchOutcome.UNIQUE
    assert result.manifest.id == "m1"


def test_missing_device_identity_keeps_declaration(device_factory) -> None:
    """设备未上报某级字段 → 该级不得剔除（缺值不等于不匹配）。"""
    matcher = Matcher((_manifest(identifier="m1", device="10e2"),))
    device = device_factory(pci_device_id=None)
    result = matcher.match(device)
    assert result.outcome is MatchOutcome.UNIQUE


def test_controller_mode_mismatch_is_narrowed(device_factory) -> None:
    """第 6 级 Controller Mode：RAID/IT 模式不匹配必须剔除（§28 故障场景）。"""
    matcher = Matcher((_manifest(identifier="m1", controller_modes=("RAID",)),))
    device = device_factory(controller_mode=ControllerMode.HBA)
    result = matcher.match(device)
    assert result.outcome is MatchOutcome.ZERO


def test_unsupported_device_type_never_matches(device_factory) -> None:
    """V1.0 无 NIC/IB Adapter → `adapter=None` 的设备不参与匹配（只读发现）。"""
    matcher = Matcher((_manifest(identifier="m1"),))
    device = device_factory(adapter=None)
    result = matcher.match(device)
    assert result.outcome is MatchOutcome.UNSUPPORTED


# ---------------------------------------------------------------------- #
# 回归：两个已修复的真实缺陷
# ---------------------------------------------------------------------- #
def test_regression_model_short_name_matches_vendor_full_name(device_factory) -> None:
    """**回归缺陷 A**：RAID Adapter 必报厂商全名（`MegaRAID 9440-8i`），
    仓库登记短名（`9440-8i`）。原先用等值比较 → 该级恒为全灭，
    导致**每一台上报了 model 的 RAID 卡都被判 NO_MATCH** 并静默从计划中消失。
    """
    matcher = Matcher((_manifest(identifier="m1", models=("9440-8i",)),))
    for reported in ("MegaRAID 9440-8i", "9440-8i", "Broadcom 9440-8i"):
        result = matcher.match(device_factory(model=reported))
        assert result.outcome is MatchOutcome.UNIQUE, f"model={reported!r} 应唯一命中"


def test_regression_unknown_model_narrows_when_declared(device_factory) -> None:
    """manifest **声明了** `models` 且设备报了互不包含的型号 → 本级剔除（真不匹配）。

    这是回归缺陷 A 的另一面：修复 `_model_affinity` 是为了让
    `MegaRAID 9440-8i` 与 `9440-8i` 相容，**不是**让该级失效。
    若本级对任何型号都放行，"设备型号与仓库登记完全对不上"就再也拦不住。
    """
    matcher = Matcher((_manifest(identifier="m1", models=("9440-8i",)),))
    result = matcher.match(device_factory(model="XYZ-9999"))
    assert result.outcome is MatchOutcome.ZERO


def test_model_level_skipped_when_device_reports_nothing(device_factory) -> None:
    """设备侧无 model → 跳过本级并保留上层结果（缺值 ≠ 不匹配）。"""
    matcher = Matcher((_manifest(identifier="m1", models=("9440-8i",)),))
    device = device_factory().model_copy(update={"model": None})
    assert matcher.match(device).outcome is MatchOutcome.UNIQUE


def test_regression_psid_matches_board_ids_declaration(device_factory) -> None:
    """**回归缺陷 B**：设备只报 `psid` 而 manifest 只声明 `board_ids` 时，
    原先的实现把两者并成一个集合做"命中即保留"，导致该级全灭 → 误判 `NO_MATCH`。
    """
    matcher = Matcher((_manifest(identifier="m1", board_ids=("BD01",)),))
    device = device_factory().model_copy(update={"board_id": None, "psid": "BD01"})
    result = matcher.match(device)
    assert result.outcome is MatchOutcome.UNIQUE


def test_regression_board_id_declaration_matches_psid_only_device(device_factory) -> None:
    """反向：manifest 声明 `psids`，设备只报 `board_id`，同样必须相容。"""
    matcher = Matcher((_manifest(identifier="m1", psids=("PSID-9",)),))
    device = device_factory().model_copy(update={"board_id": "BD01", "psid": None})
    result = matcher.match(device)
    assert result.outcome is MatchOutcome.UNIQUE


def test_board_conflict_on_both_sides_narrows(device_factory) -> None:
    """双方都有值且不等 → 必须剔除（这才是该级真正要拦的情形）。"""
    matcher = Matcher((_manifest(identifier="m1", board_ids=("BD99",)),))
    result = matcher.match(device_factory(board_id="BD01"))
    assert result.outcome is MatchOutcome.ZERO


def test_device_without_any_board_identity_keeps_pool(device_factory) -> None:
    """设备侧 board_id 与 psid 都缺失 → 该级返回原池，不得全灭。"""
    matcher = Matcher((_manifest(identifier="m1", board_ids=("BD01",)),))
    device = device_factory().model_copy(update={"board_id": None, "psid": None})
    result = matcher.match(device)
    assert result.outcome is MatchOutcome.UNIQUE


# ---------------------------------------------------------------------- #
# 健壮性
# ---------------------------------------------------------------------- #
def test_manifest_without_models_kept_for_ambiguity_check(device_factory) -> None:
    """未声明 `models` 的 manifest 必须保留，交后续歧义判定接手。"""
    matcher = Matcher((_manifest(identifier="m1"),))
    result = matcher.match(device_factory(model="Anything-At-All"))
    assert result.outcome is MatchOutcome.UNIQUE


@pytest.mark.parametrize("health", [HealthStatus.OPTIMAL, HealthStatus.DEGRADED])
def test_health_does_not_affect_matching(device_factory, health: HealthStatus) -> None:
    """健康状态属**预检查**门槛，不是匹配条件 —— 两者混淆会让降级卡直接消失。"""
    matcher = Matcher((_manifest(identifier="m1"),))
    assert matcher.match(device_factory(health=health)).outcome is MatchOutcome.UNIQUE


def test_matcher_is_deterministic_across_runs(device_factory) -> None:
    """同样输入必须给同样结论（顺序无关）。"""
    manifests = (_manifest(identifier="m1"), _manifest(identifier="m2"))
    forward = Matcher(manifests).match(device_factory())
    backward = Matcher(tuple(reversed(manifests))).match(device_factory())
    assert forward.outcome is backward.outcome is MatchOutcome.AMBIGUOUS
