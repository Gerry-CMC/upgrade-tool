"""V1.14：**动作判定不再看版本高低** —— 同版本 / 降级一样刷。

用户既然已经选定了目标（GUI 第 2 步点名，或 CLI 显式给出范围），工具再按版本
高低判 ``SKIP`` / ``BLOCK`` 只会逼着人去改仓库或改计划文件。现场真实诉求有两类：

* **同版本重刷**：上次刷完没重启激活，这次带重启再刷一遍；
* **降级重刷**：把高版本刷回仓库里那一版。

本文件钉住的正是这条口径 —— 以及**没有跟着一起消失的安全网**：

* 无 Adapter → ``UNSUPPORTED``；零命中 → ``NO_MATCH``；多命中 → ``BLOCK``；
* "目标不高于现版本"必须写 ``force_override`` 留痕（否则审计只看到一片 UPGRADE）；
* ``UpgradePlanner`` 不许再长出"版本 → 动作"的映射函数（``decide_action`` 已删）。

负向验证：把 ``build_entry`` 的 ④ 段改回按 ``version_compare`` 判 SKIP / BLOCK，
本文件前三个用例立刻变红；把 ``decide_action`` 加回来，最后一个用例变红。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from firmware_manager.cli import upgrade as upgrade_module
from firmware_manager.constants import ErrorCode, PlanAction, RollbackPath
from firmware_manager.core.planner import planner as planner_module
from firmware_manager.core.planner.planner import UpgradePlanner

pytestmark = pytest.mark.failure_scenario

_TARGET = "2.10.0.6"  # conftest 夹具里 manifest 的 target_version


@pytest.fixture
def planner(settings_path):
    from firmware_manager.config import load_settings

    return UpgradePlanner(settings=load_settings(settings_path), firmware_repo_hash="0" * 64)


# ---------------------------------------------------------------------- #
# 1. 版本不再决定动作
# ---------------------------------------------------------------------- #
def test_same_version_is_still_planned_as_an_upgrade(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """设备已在目标版本上（旧逻辑判 ``SKIP``）→ 仍判 ``UPGRADE``。"""
    manifest = manifests[0]
    device = device_factory(firmware_version=manifest.target_version)

    entry = planner.build_entry(host=host, device=device, manifest=manifest, matched_count=1)

    assert entry.action is PlanAction.UPGRADE, (
        "同版本重刷是现场真实诉求（例如上次刷完没重启激活）；判 SKIP 等于替用户做决定"
    )
    assert entry.reason is None
    assert entry.firmware_id == manifest.id


def test_lower_target_version_is_still_planned_as_an_upgrade(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """设备当前版本**高于**目标（旧逻辑判 ``BLOCK`` 的降级场景）→ 仍判 ``UPGRADE``。"""
    manifest = manifests[0]
    device = device_factory(firmware_version="9.99")  # 语义上 > 2.10.0.6

    entry = planner.build_entry(host=host, device=device, manifest=manifest, matched_count=1)

    assert entry.action is PlanAction.UPGRADE
    assert entry.current_version == "9.99"
    assert entry.target_version == manifest.target_version
    assert entry.reason is None


def test_unparsable_current_version_no_longer_blocks_the_plan(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """当前版本读不到 / 不可解析（旧逻辑判 ``BLOCK``）→ 也排进计划。

    执行期预检（``_check_version_parsable``）仍会 fail-closed 拦下 —— 那才是
    "设备当下到底是什么状态"该被检查的时机；计划期拦它只会让整条流水线
    因为一次读取失败而什么也做不了。
    """
    for current in ("", "not-a-version"):
        entry = planner.build_entry(
            host=host,
            device=device_factory(firmware_version=current),
            manifest=manifests[0],
            matched_count=1,
        )
        assert entry.action is PlanAction.UPGRADE, current


# ---------------------------------------------------------------------- #
# 2. 留痕：同版本 / 降级必须自证
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("current", [_TARGET, "9.99"])
def test_same_or_lower_target_records_the_override(
    planner: UpgradePlanner, host, device_factory, manifests, current: str
) -> None:
    """目标不高于现版本时写 ``force_override`` —— 计划文件要能回答"为什么没被拦"。"""
    entry = planner.build_entry(
        host=host,
        device=device_factory(firmware_version=current),
        manifest=manifests[0],
        matched_count=1,
    )

    assert entry.force_override == "user-selected-target"


def test_a_real_upgrade_stays_silent(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """真正的升级（当前 < 目标）不该带 override —— 满屏 override 等于没有 override。"""
    entry = planner.build_entry(
        host=host,
        device=device_factory(firmware_version="1.0.0"),
        manifest=manifests[0],
        matched_count=1,
    )

    assert entry.force_override is None


# ---------------------------------------------------------------------- #
# 3. 安全网一条都没少
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("adapter", [None, "PciFallback"])
def test_devices_without_a_flashing_adapter_stay_unsupported(
    planner: UpgradePlanner, host, device_factory, manifests, adapter
) -> None:
    """只读 PCI 兜底绝不能因为"不再比版本"而被排进 UPGRADE（§11.1）。"""
    entry = planner.build_entry(
        host=host,
        device=device_factory(adapter=adapter),
        manifest=manifests[0],
        matched_count=1,
    )

    assert entry.action is PlanAction.UNSUPPORTED
    assert entry.reason is ErrorCode.UNSUPPORTED_DEVICE


def test_zero_matches_stays_no_match(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    entry = planner.build_entry(host=host, device=device_factory(), manifest=None, matched_count=0)

    assert entry.action is PlanAction.NO_MATCH
    assert entry.reason is ErrorCode.NO_FIRMWARE_MATCH


def test_ambiguous_matches_stay_blocked(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """多命中仍必须阻断 —— 它和"版本高低"是两回事，不能一起放掉（§2.2）。"""
    entry = planner.build_entry(
        host=host, device=device_factory(), manifest=manifests[0], matched_count=2
    )

    assert entry.action is PlanAction.BLOCK
    assert entry.reason is ErrorCode.AMBIGUOUS_FIRMWARE_MATCH


def test_rollback_metadata_is_never_written(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """回滚功能已停用（2026-09-29）：条目一律不带回滚元数据。

    夹具里 bank 版本等于原版本（旧实现据此判 ``BACKUP_BANK``）—— 现在也是 NONE。
    """
    entry = planner.build_entry(
        host=host,
        device=device_factory(firmware_version="1.0.0", backup_bank_version="1.0.0"),
        manifest=manifests[0],
        matched_count=1,
    )

    assert entry.rollback_path is RollbackPath.NONE
    assert entry.rollback_supported is False
    assert entry.rollback_artifact is None


# ---------------------------------------------------------------------- #
# 4. CLI 侧：不传 --plan 的临时计划同样不比版本
# ---------------------------------------------------------------------- #
class _Snapshot:
    def __init__(self, devices) -> None:
        self.devices = list(devices)
        self.failures: list = []


def test_adhoc_cli_plan_upgrades_a_device_already_at_target(
    ctx, host, device_factory, manifests, monkeypatch
) -> None:
    """``upgrade`` 不传 ``--plan`` 时的即时计划走同一条路 —— 也必须不再比版本。

    只替掉"发现"这一步（真机才需要 SSH），匹配 / 规划 / 摘要全是真链路。
    """
    device = device_factory(firmware_version=manifests[0].target_version)
    monkeypatch.setattr(upgrade_module, "snapshot_of", lambda *a, **k: _Snapshot([device]))
    monkeypatch.setattr(upgrade_module, "repo_hash_of", lambda repo: "0" * 64)

    document = upgrade_module._build_adhoc_plan(
        ctx,
        hosts=[host],
        manifests=list(manifests),
        repo=None,
        include=(),
        exclude=(),
        reboot_after=False,
    )

    assert document.summary.upgrade_planned == 1
    entry = document.plans[0]
    assert entry.action is PlanAction.UPGRADE
    assert entry.force_override == "user-selected-target"


# ---------------------------------------------------------------------- #
# 5. 结构护栏：不许再长出"版本 → 动作"的映射
# ---------------------------------------------------------------------- #
def _planner_tree() -> ast.Module:
    return ast.parse(Path(planner_module.__file__).read_text(encoding="utf-8"))


def test_decide_action_is_gone() -> None:
    """``decide_action``（版本 → SKIP/BLOCK 的映射）必须保持删除状态。

    留着它，下一个想"顺手拦一下版本"的人会直接复用，而它正是这一轮要去掉的东西。
    """
    names = {
        node.name
        for node in ast.walk(_planner_tree())
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    assert "decide_action" not in names


def test_build_entry_never_returns_skip() -> None:
    """``build_entry`` 体内不许再出现 ``PlanAction.SKIP``（AST 判据，比 grep 可靠）。

    ``SKIP`` 现在只可能来自**人工编辑的计划文件**，不能由 Planner 自动判出。
    """
    for node in ast.walk(_planner_tree()):
        if not isinstance(node, ast.FunctionDef) or node.name != "build_entry":
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Attribute) and inner.attr == "SKIP":
                pytest.fail("build_entry 又在按版本判 SKIP 了：版本不再决定动作（V1.14）")
        return
    pytest.fail("没找到 build_entry —— 函数被改名/删除，本护栏失效")


# ---------------------------------------------------------------------- #
# 5. V1.25：执行期的"计划一致性"里也不再比对版本
# ---------------------------------------------------------------------- #
# 背景：V1.14 只把"版本高低"从**动作判定**里拿掉了，执行期还有两处拿版本拦路 ——
# ① ``planner.consistency.PlanConsistencyCheck`` 的 ③；② 预检的 ``plan_consistency``。
# 用户口径（2026-10-06）："删除所有版本对比校验，允许降级操作"。
#
# 最典型的误伤是**同一张物理卡的多个控制器**：c1 刷完复位会让 c0 的计划基线一起变，
# 轮到 c0 时被判"计划过期，须重新 plan"（现场 ``JOB-20260930T014344-GERRY-PC-001``）。
# 停用的是"版本对比"，**不是**身份判据 —— 下面两条负向用例钉住这条边界。
def _task_of(entry, *, original_version: str | None):
    from firmware_manager.core.models.task import UpgradeTask

    return UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20261006T004440-GERRY-PC-001",
        host_id=entry.host_id,
        device_id=entry.device_id,
        pci_address=entry.pci_address,
        current_version=original_version,
        original_version=original_version,
        target_version=entry.target_version,
    )


def _consistency():
    from firmware_manager.core.planner.consistency import PlanConsistencyCheck

    return PlanConsistencyCheck(firmware_repo_hash="0" * 64, snapshot_hash="a" * 64)


def test_plan_consistency_ignores_a_version_change(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """设备版本在计划之后变了（同卡兄弟先刷完 / 手工重刷 / 降级）→ 不再判 ``STALE_PLAN``。"""
    entry = planner.build_entry(
        host=host,
        device=device_factory(firmware_version="2.10.0.6"),
        manifest=manifests[0],
        matched_count=1,
    )
    live = device_factory(firmware_version="2.10.0.7")  # 被前一条 Task 改过的版本

    violations = _consistency().verify(
        entry,
        live_device=live,
        repo_manifest=None,
        # ④ 逐组件（组件同升）：给每个锁定了包的组件各一份实际哈希
        repo_file_sha256_by_component={
            item.component: item.image_sha256 for item in entry.components
        },
    )

    assert violations == [], (
        "版本对比已停用（V1.25）：不该再据「版本变了」判计划过期 —— "
        f"实际 {[v.detail for v in violations]}"
    )


def test_plan_consistency_still_catches_the_wrong_device(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """停用版本对比 ≠ 放行一切：BDF 变了（换了卡 / 换了槽位）照样 ``STALE_PLAN``。"""
    entry = planner.build_entry(
        host=host,
        device=device_factory(firmware_version="2.10.0.6"),
        manifest=manifests[0],
        matched_count=1,
    )
    live = device_factory(firmware_version="2.10.0.6", pci_address="0000:3c:00.0")

    violations = _consistency().verify(
        entry,
        live_device=live,
        repo_manifest=None,
        # ④ 逐组件（组件同升）：给每个锁定了包的组件各一份实际哈希
        repo_file_sha256_by_component={
            item.component: item.image_sha256 for item in entry.components
        },
    )

    assert [v.check_index for v in violations] == [2]


def test_preflight_plan_consistency_ignores_a_version_change(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """预检侧的同项（``_check_plan_consistency``）同样不再比版本。"""
    from firmware_manager.core.preflight.checks import PreflightEngine

    entry = planner.build_entry(
        host=host,
        device=device_factory(firmware_version="2.10.0.6"),
        manifest=manifests[0],
        matched_count=1,
    )
    task = _task_of(entry, original_version="2.10.0.6")

    result = PreflightEngine._check_plan_consistency(
        entry=entry, device=device_factory(firmware_version="2.10.0.7"), task=task
    )

    assert result is None


def test_preflight_plan_consistency_still_catches_the_wrong_device(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    from firmware_manager.core.preflight.checks import PreflightEngine

    entry = planner.build_entry(
        host=host,
        device=device_factory(firmware_version="2.10.0.6"),
        manifest=manifests[0],
        matched_count=1,
    )
    task = _task_of(entry, original_version="2.10.0.6")

    result = PreflightEngine._check_plan_consistency(
        entry=entry,
        device=device_factory(firmware_version="2.10.0.6", pci_address="0000:3c:00.0"),
        task=task,
    )

    assert result is not None
    assert result.error_code is ErrorCode.STALE_PLAN


# ---------------------------------------------------------------------- #
# 6. V1.25：`VERSION_UNPARSABLE` 硬拦也停用（版本读不出来照样刷）
# ---------------------------------------------------------------------- #
def test_version_parsable_gate_is_gone() -> None:
    """设备当前版本读不到 / 解不出**不再硬阻断**（用户口径"删除所有版本对比校验"）。

    结构判据（表 + 接线 + 方法三处都要没有），因为这一项删得不彻底时
    最可能的形态就是"表里注释掉了、接线还留着"——那正是本项目反复出现的
    "声明与实现漂移"（`tests/test_preflight_wiring.py` 只能保证两者**一致**，
    保证不了两者都该消失）。
    """
    import ast

    from firmware_manager.core.preflight import checks as checks_module

    assert "version_parsable" not in {item.name for item in checks_module.PREFLIGHT_ITEMS}
    assert not hasattr(checks_module.PreflightEngine, "_check_version_parsable"), (
        "版本可解析性检查必须保持停用（方法体已整体注释）"
    )

    tree = ast.parse(Path(checks_module.__file__).read_text(encoding="utf-8"))
    wiring = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_upgrade_checks"
    )
    wired = {node.attr for node in ast.walk(wiring) if isinstance(node, ast.Attribute)}

    assert "_check_version_parsable" not in wired, "预检又接回了版本可解析性硬拦"
