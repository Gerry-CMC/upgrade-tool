"""按**用户选定版本**生成计划条目（V1.2 起：GUI 不做版本判断）。

现场常常明确知道"就要刷成仓库里这一版"，再让工具按版本高低拦一道，只会逼着人
去改仓库或改计划文件。于是界面上由用户点名产品型号 + 固件版本，Core 侧对应新增
:meth:`UpgradePlanner.build_selected_entry`。

**V1.14 起 :meth:`UpgradePlanner.build_entry` 也不再比版本**（见
``tests/test_no_version_gate.py``），本文件因此专注在 ``build_selected_entry``
真正独有的东西上：``allow_downgrade`` 开关与身份闸门。

**移除的是"目标从哪来"的判定，不是安全约束**。本文件钉住的正是这条边界：

* 动作恒为 ``UPGRADE``（不再有 SKIP / BLOCK）；
* risk_level / order_hint 与 :meth:`UpgradePlanner.build_entry` 完全一致；
* **回滚功能已停用（2026-09-29）**：条目一律不带回滚元数据（NONE / False / C），
  点名 ``rollback_target`` 也不再产生任何效果；
* 降级 / 已达标场景必须写 ``force_override`` 留痕（否则审计只能看到一条无异常的 UPGRADE）；
* 无 Adapter / 无 Manifest 仍分别判 ``UNSUPPORTED`` / ``NO_MATCH``；
* **点名的固件与设备身份不符**（型号冲突）也判 ``NO_MATCH`` —— 判据与分发范围同源，
  见本文件下半部分（2026-09-28 现场：选 9560-16i、机上实际是 9560-8i）。
"""

from __future__ import annotations

import pytest

from firmware_manager.constants import ErrorCode, PlanAction, RiskLevel, RollbackClass, RollbackPath
from firmware_manager.core.models.plan import UpgradePlanEntry
from firmware_manager.core.planner.planner import UpgradePlanner

pytestmark = pytest.mark.failure_scenario


@pytest.fixture
def planner(settings_path):
    from firmware_manager.config import load_settings

    return UpgradePlanner(settings=load_settings(settings_path), firmware_repo_hash="0" * 64)


def test_selected_entry_upgrades_regardless_of_version_order(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """设备当前版本**高于**所选目标（旧逻辑会 BLOCK 的降级场景）仍判 UPGRADE。"""
    manifest = manifests[0]  # target_version = 2.10.0.6
    device = device_factory(firmware_version="7.20")

    entry = planner.build_selected_entry(host=host, device=device, manifest=manifest)

    assert entry.action is PlanAction.UPGRADE
    assert entry.target_version == manifest.target_version
    assert entry.current_version == "7.20"
    assert entry.reason is None


def test_selected_entry_records_the_override_for_audit(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """降级 / 已达标必须留痕：计划文件要能自证"这一条为什么没被拦"。"""
    manifest = manifests[0]
    for current in ("7.20", manifest.target_version):  # 更高 与 相等
        entry = planner.build_selected_entry(
            host=host, device=device_factory(firmware_version=current), manifest=manifest
        )
        assert entry.force_override == "user-selected-target", current


def test_selected_entry_stays_silent_when_it_is_a_real_upgrade(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """正常升级（当前 < 目标）不该带 override 记录 —— 满屏 override 会让它失去意义。

    注意 fixture 的版本命名有坑：``6.14`` 在 §2.3 的语义序里**大于** ``2.10.0.6``
    （首段 6 > 2），所以这里显式用一个真正更低的版本。
    """
    entry = planner.build_selected_entry(
        host=host, device=device_factory(firmware_version="1.0.0"), manifest=manifests[0]
    )

    assert entry.force_override is None


def test_selected_entry_can_keep_the_safety_net(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """``allow_downgrade=False`` 时保留旧的安全网（判 BLOCK），供调用方按需选择。"""
    entry = planner.build_selected_entry(
        host=host,
        device=device_factory(firmware_version="7.20"),
        manifest=manifests[0],
        allow_downgrade=False,
    )

    assert entry.action is PlanAction.BLOCK
    assert entry.reason is not None


@pytest.mark.parametrize("adapter", [None, "PciFallback"])
def test_selected_entry_treats_readonly_pci_fallback_as_unsupported(
    planner: UpgradePlanner, host, device_factory, manifests, adapter
) -> None:
    """**只读 PCI 兜底绝不能排进 UPGRADE**（§11.1）。

    真机复现：srv-003 上三张 Linkdata HBA 只被 ``lspci`` 看到（``current_version:
    unknown``、``adapter="PciFallback"``），却被排进计划并判 ``UPGRADE``，
    执行期逐台 ``TOOL_MISSING：Adapter PciFallback 不可用或未注册`` ——
    界面上的"任务闭环"里三台全是"已阻断"。

    根因是旧判据 ``if not device.adapter`` 只拦"名字为空"，而兜底**会写**
    ``adapter="PciFallback"`` 这个注册表里根本不存在的占位名，于是判据恒为假。
    正确判据是"名字能在 ``ADAPTER_REGISTRY`` 里查到"。
    """
    device = device_factory(firmware_version="", adapter=adapter)

    entry = planner.build_selected_entry(host=host, device=device, manifest=manifests[0])

    assert entry.action is PlanAction.UNSUPPORTED, (
        "没有可刷写 Adapter 的设备只能判 UNSUPPORTED；排进 UPGRADE 等于给现场一条注定失败的条目"
    )
    assert entry.reason is ErrorCode.UNSUPPORTED_DEVICE


def test_selected_entry_refuses_a_manifest_that_does_not_serve_the_device(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """点名也不越过**身份**匹配：设备型号与 Manifest 声明冲突 → ``NO_MATCH``。

    2026-09-28 现场：第 2 步选 9560-16i，目标机上实际插的是 9560-8i，两款卡在
    ``products.yaml`` 里共用同一个 PCI ID（``1000:10e2``）→ 设备按 PCI 被归到
    9560-16i 名下、计划里排出一条 UPGRADE；而分发/执行期用
    ``Matcher.manifest_matches_device`` 按**型号**判否 → "计划说 1 台待刷、
    传送却说没有任何主机有这款卡"，用户点了「一键升级」后一路走到执行才失败。

    计划期必须问同一个问题：**排得进去的，必须送得出去**。
    """
    manifest = manifests[0].model_copy(
        update={"identity": manifests[0].identity.model_copy(update={"models": ("9560-16i",)})}
    )
    device = device_factory(model="MegaRAID 9560-8i 4GB")

    entry = planner.build_selected_entry(host=host, device=device, manifest=manifest)

    assert entry.action is PlanAction.NO_MATCH, (
        "型号对不上的设备排进 UPGRADE，等于给现场一条注定失败（且可能刷错卡）的条目"
    )
    assert entry.reason is ErrorCode.NO_FIRMWARE_MATCH
    assert entry.firmware_id is None, "不刷的条目不得锁定固件身份"


def test_selected_entry_accepts_the_same_model_written_differently(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """同一型号的不同写法（``9560-16i`` vs ``MegaRAID 9560-16i 4GB``）必须放行。

    这条是上一条的**反向对照**：闸门只认"确定冲突"，不能把正常的前后缀差异
    判成不匹配 —— 那会让"明明选了这张卡却排不进计划"。
    """
    manifest = manifests[0].model_copy(
        update={"identity": manifests[0].identity.model_copy(update={"models": ("9560-16i",)})}
    )

    entry = planner.build_selected_entry(
        host=host, device=device_factory(model="MegaRAID 9560-16i 4GB"), manifest=manifest
    )

    assert entry.action is PlanAction.UPGRADE


def test_selected_entry_still_plans_when_the_device_model_is_unreadable(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """设备型号读不到时**退化放行**（宁可多送、不可漏送）。

    lspci 级别的只读发现常常只有 PCI ID、没有型号。此时判不出冲突，
    若按"判不出就拦"处理，那些机器会整批排不进计划。
    """
    manifest = manifests[0].model_copy(
        update={"identity": manifests[0].identity.model_copy(update={"models": ("9560-16i",)})}
    )

    entry = planner.build_selected_entry(
        host=host, device=device_factory(model=None), manifest=manifest
    )

    assert entry.action is PlanAction.UPGRADE


def test_selected_entry_carries_no_rollback_metadata(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """回滚功能已停用（2026-09-29）：条目一律不带回滚元数据。

    夹具的 manifest 声明了 backup bank、且设备实测 ``backup_bank_version`` 等于
    原始版本（旧实现会据此判 ``BACKUP_BANK``）—— 现在也只落 NONE / False / C。
    """
    entry = planner.build_selected_entry(
        host=host,
        device=device_factory(firmware_version="1.0.0", backup_bank_version="1.0.0"),
        manifest=manifests[0],
    )

    assert entry.rollback_path is RollbackPath.NONE
    assert entry.rollback_supported is False
    assert entry.rollback_class is RollbackClass.C
    assert entry.rollback_version is None
    assert entry.rollback_artifact is None


def test_selected_entry_rollback_fields_never_depend_on_the_bank(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """bank 版本与原始版本是否一致都不影响结果 —— §10.3 决策表已停用。"""
    for bank in ("1.0.0", "0.9.0", None):
        entry = planner.build_selected_entry(
            host=host,
            device=device_factory(firmware_version="1.0.0", backup_bank_version=bank),
            manifest=manifests[0],
        )
        assert entry.rollback_path is RollbackPath.NONE, bank
        assert entry.rollback_supported is False, bank


def test_selected_entry_keeps_risk_and_order_semantics(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """risk_level / order_hint 仍按 §11.4 / §16.2 计算（不因"用户点名"而免检）。"""
    device = device_factory(firmware_version="1.0.0").model_copy(update={"is_boot_device": "yes"})
    entry = planner.build_selected_entry(host=host, device=device, manifest=manifests[0])

    assert entry.risk_level is RiskLevel.HIGH
    assert entry.order_hint >= 900  # 启动盘控制器恒最后（DEFAULT_ORDER_HINT_BOOT_DEVICE）


def test_selected_entry_marks_devices_without_adapter_as_unsupported(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """无 Adapter 的设备只读发现，永不刷写 —— 用户点了名也不行。"""
    entry = planner.build_selected_entry(
        host=host, device=device_factory(adapter=None), manifest=manifests[0]
    )

    assert entry.action is PlanAction.UNSUPPORTED
    assert entry.reason is not None


def test_selected_entry_locks_firmware_identity(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """``firmware_id`` / ``firmware_sha256`` 必须锁进计划：执行期据此比对防换包（§11.3）。"""
    manifest = manifests[0]
    entry = planner.build_selected_entry(host=host, device=device_factory(), manifest=manifest)

    assert entry.firmware_id == manifest.id
    assert entry.firmware_sha256 == manifest.firmware.sha256


def test_selected_entry_is_a_valid_plan_entry(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """产出的必须是合法 :class:`UpgradePlanEntry`（模型自身的交叉校验就是一道防线）。"""
    entry = planner.build_selected_entry(host=host, device=device_factory(), manifest=manifests[0])

    assert isinstance(entry, UpgradePlanEntry)
    assert entry.pci_address
    assert entry.controller_alias == "c0"


def test_plan_document_from_selected_entries_is_consistent(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """整份计划文档要能通过 Schema 与摘要计算（summary.upgrade_planned 是确认框的依据）。"""
    devices = [device_factory(firmware_version="6.14")]
    entries = [
        planner.build_selected_entry(host=host, device=device, manifest=manifests[0])
        for device in devices
    ]

    document = planner.build_document(
        entries=entries,
        snapshot_hash=planner.snapshot_hash(devices),
        scope_include=("product=acme::x@2.10.0.6",),
        scope_hosts=(host.id,),
    )

    assert document.summary.devices_total == 1
    assert document.summary.upgrade_planned == 1
    assert document.scope.include == ("product=acme::x@2.10.0.6",)
    assert [item.device_id for item in document.upgrade_entries()] == [devices[0].device_id]


# ---------------------------------------------------------------------- #
# V1.3 的「点名回滚版本」入口已随回滚功能停用（2026-09-29）而失效
# ---------------------------------------------------------------------- #
def test_rollback_target_is_ignored_now_that_rollback_is_disabled(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """点名「回滚版本」不再产生任何效果（GUI 也已撤掉该下拉）。"""
    from firmware_manager.core.planner.planner import RollbackTarget

    entry = planner.build_selected_entry(
        host=host,
        device=device_factory(firmware_version="6.14", backup_bank_version="0.9.0"),
        manifest=manifests[0],
        rollback_target=RollbackTarget(version="6.14", artifact="/tmp/rb-6.14.bin"),
    )

    assert entry.rollback_path is RollbackPath.NONE
    assert entry.rollback_version is None
    assert entry.rollback_artifact is None


def test_rollback_target_does_not_change_the_plan_at_all(
    planner: UpgradePlanner, host, device_factory, manifests
) -> None:
    """传与不传 ``rollback_target``，计划条目逐字段一致。"""
    from firmware_manager.core.planner.planner import RollbackTarget

    device = device_factory(firmware_version="1.0.0", backup_bank_version=None)
    without = planner.build_selected_entry(host=host, device=device, manifest=manifests[0])
    with_target = planner.build_selected_entry(
        host=host,
        device=device,
        manifest=manifests[0],
        rollback_target=RollbackTarget(version="6.14", artifact="/tmp/rb-6.14.bin"),
    )

    assert without == with_target


def test_discovery_engine_accepts_a_device_type_narrowing(settings_path) -> None:
    """扫描按选中产品收窄设备类型（省掉无谓的厂商 CLI 调用与超时等待）。"""
    from firmware_manager.config import load_settings
    from firmware_manager.constants import DeviceType
    from firmware_manager.core.discovery.engine import DiscoveryEngine
    from firmware_manager.core.models.host import Host

    engine = DiscoveryEngine(
        host=Host(id="srv", address="10.0.0.1", username="root"),
        settings=load_settings(settings_path),
        device_types=(DeviceType.RAID,),
    )

    assert engine._device_types == (DeviceType.RAID,)


def test_discovery_engine_falls_back_to_full_order_on_an_empty_narrowing(
    settings_path,
) -> None:
    """收窄集合为空时回退全量发现：不能因为筛选条件本身没有探测能力就判整台失败。"""
    from firmware_manager.config import load_settings
    from firmware_manager.core.discovery.engine import _DISCOVERY_ORDER, DiscoveryEngine
    from firmware_manager.core.models.host import Host

    engine = DiscoveryEngine(
        host=Host(id="srv", address="10.0.0.1", username="root"),
        settings=load_settings(settings_path),
        device_types=(),
    )

    assert engine._device_types == _DISCOVERY_ORDER
