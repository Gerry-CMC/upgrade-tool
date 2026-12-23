"""组件化升级（CPLD / Firmware）: 选择入口与命令来源的回归用例（2026-10-15）。

用户诉求原文: "CPLD 和 Firmware 升级如何选择，GUI 界面没有看到选择入口"。
需求先于 PRD: 先把入口与链路做出来，再回填 §10.2 / §19.3（见
docs/plans/2026-10-15-component-upgrade-cpld-firmware.md）。

本模块钉住四件事，每一件失效都会造成**静默的错刷或漏刷**:

1. 组件缺省是 firmware —— 旧计划 / 旧脚本 / 旧 manifest 行为逐字不变;
2. Matcher 按组件**分区**（不是第七级收窄）—— 同卡的两份包不会互相判歧义;
3. CPLD 走**独立子命令**且**不带 fwtype** —— fwtype 选错会把固件镜像刷进 CPLD 区，
   不可逆;
4. CPLD 的"实测版本"读 cpld_version，不是 firmware_version —— 否则每一次 CPLD
   升级都会在刷完之后被判失败。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from firmware_manager.adapters.base import AdapterContext, DeviceAdapter
from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter
from firmware_manager.adapters.linkdata.hba import Ps3HBAAdapter
from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter
from firmware_manager.adapters.linkdata.switch import Ps3SwitchAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import COMPONENT_LABELS, ERROR_CODES, Component, ErrorCode
from firmware_manager.core.matcher.matcher import Matcher, MatchOutcome
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.plan import ComponentPlan, UpgradePlanEntry
from firmware_manager.core.models.task import TaskComponent, UpgradeTask
from firmware_manager.core.verify.verifier import VerifyEngine

pytestmark = pytest.mark.failure_scenario


def _manifest(*, identifier: str, component: Component = Component.FIRMWARE) -> FirmwareManifest:
    """最小可用 Manifest（真实 Schema，走 pydantic 校验）。"""
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": identifier,
            "vendor": "broadcom",
            "device_type": "raid",
            "adapter": "MockAdapter",
            "component": component.value,
            "identity": {
                "pci": [{"vendor": "1000", "device": "10e2"}],
                "controller_modes": ["RAID"],
            },
            "target_version": "2.10.0.6",
            "version": {"field": "FW Package", "regex": r"FW Package\s+([0-9]+\.[0-9]+)"},
            "firmware": {"file": "firmware/m1.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "storcli64", "min_tool_version": "007.1005"},
            "verify": {"expected_version": "2.10.0.6"},
            "rollback": {"supported": False, "rollback_class": "C"},
            "reboot_required": False,
            "risk_level": "medium",
        }
    )


def _linkdata(*, flash_command: str | None = None, cpld: str | None = None) -> LinkdataRAIDAdapter:
    stub = SimpleNamespace()
    adapter = LinkdataRAIDAdapter(
        ssh=stub, sftp=stub, executor=SimpleNamespace(), settings=Settings()
    )
    adapter.bind_context(AdapterContext(flash_command=flash_command, cpld_flash_command=cpld))
    return adapter


def test_component_defaults_to_firmware_everywhere() -> None:
    """旧计划 / 旧 manifest 载入后组件必须是 firmware（否则所有既有资产都变成 CPLD）。"""
    assert _manifest(identifier="legacy").component is Component.FIRMWARE
    # 2026-10-15 起组件信息是 ``components`` 列表（唯一真源），单值视图是派生的：
    # 这里钉「缺省组件」与「空列表读作 None」两件事。
    assert ComponentPlan.model_fields["component"].default is Component.FIRMWARE
    assert TaskComponent.model_fields["component"].default is Component.FIRMWARE
    assert UpgradePlanEntry.model_fields["components"].default == ()
    assert UpgradeTask.model_fields["components"].default == ()
    assert COMPONENT_LABELS[Component.FIRMWARE] == "固件"
    assert COMPONENT_LABELS[Component.CPLD] == "CPLD"
    assert "COMPONENT_COMMAND_MISSING" in ERROR_CODES
    assert ErrorCode.COMPONENT_COMMAND_MISSING == "COMPONENT_COMMAND_MISSING"


def test_matcher_partitions_by_component(device_factory) -> None:
    """同卡同时有固件包与 CPLD 包时，按组件分区后各自唯一命中。"""
    firmware = _manifest(identifier="fw")
    cpld = _manifest(identifier="cpld", component=Component.CPLD)
    device = device_factory()

    fw_result = Matcher((firmware, cpld), component=Component.FIRMWARE).match(device)
    assert fw_result.outcome is MatchOutcome.UNIQUE, fw_result.reason
    assert fw_result.manifest is firmware

    cpld_result = Matcher((firmware, cpld), component=Component.CPLD).match(device)
    assert cpld_result.outcome is MatchOutcome.UNIQUE, cpld_result.reason
    assert cpld_result.manifest is cpld


def test_mixed_repository_without_component_stays_ambiguous(device_factory) -> None:
    """不分区（既有调用方）时两份包仍然互相歧义 —— 钉住"没有偷偷改默认行为"。"""
    result = Matcher(
        (_manifest(identifier="fw"), _manifest(identifier="cpld", component=Component.CPLD))
    ).match(device_factory())
    assert result.outcome is MatchOutcome.AMBIGUOUS, result.outcome


def test_only_linkdata_declares_cpld_support() -> None:
    """没有 CPLD 实据的家族**不许**被选中刷 CPLD（否则就是"选了却不刷"）。"""
    for adapter in (LinkdataRAIDAdapter, Ps3HBAAdapter, Ps3SwitchAdapter):
        assert Component.CPLD in adapter.SUPPORTED_COMPONENTS, adapter.name
        assert Component.FIRMWARE in adapter.SUPPORTED_COMPONENTS, adapter.name
    assert BroadcomRAIDAdapter.SUPPORTED_COMPONENTS == (Component.FIRMWARE,)
    assert DeviceAdapter.SUPPORTED_COMPONENTS == (Component.FIRMWARE,)


def test_cpld_template_is_a_separate_subcommand_without_fwtype() -> None:
    """CPLD 与固件主体是**两条不同子命令**；CPLD 侧出现 fwtype 就是"刷错区"的前兆。"""
    for adapter in (LinkdataRAIDAdapter, Ps3SwitchAdapter):
        template = adapter._CMD_FLASH_CPLD
        assert "download cpld file={remote_fw}" in template, template
        assert "fwtype" not in template, template
    assert LinkdataRAIDAdapter._CMD_FLASH_CPLD != LinkdataRAIDAdapter._CMD_FLASH
    assert Ps3SwitchAdapter._CMD_FLASH_CPLD.startswith("ps3cli /psw")
    assert LinkdataRAIDAdapter._CMD_FLASH_CPLD.startswith("ps3cli /c")


def test_cpld_override_uses_the_cpld_key_not_the_firmware_key() -> None:
    """产品表的 cpld_upgrade_command 与 upgrade_command 同权，但**互不串用**。"""
    table_cpld = "ps3cli /c{c_index} download cpld file={remote_fw}"
    both = _linkdata(
        flash_command="ps3cli /c{c_index} download file={remote_fw} ResetNow",
        cpld=table_cpld,
    )
    assert both.flash_command_template(both._CMD_FLASH_CPLD, component=Component.CPLD) == table_cpld
    assert both.flash_command_rejected(component=Component.CPLD) is None

    # 只登了固件那条命令时，CPLD 路径**不得**读它 ——
    # 读错的后果是拿固件命令去刷 CPLD 区。
    fw_only = _linkdata(
        flash_command="ps3cli /c{c_index} download file={remote_w} ResetNow".replace(
            "{remote_w}", "{remote_fw}"
        )
    )
    assert (
        fw_only.flash_command_template(
            LinkdataRAIDAdapter._CMD_FLASH_CPLD, component=Component.CPLD
        )
        == LinkdataRAIDAdapter._CMD_FLASH_CPLD
    )
    assert fw_only.flash_command_rejected(component=Component.CPLD) is None


def test_bad_cpld_command_is_refused_for_the_same_reasons() -> None:
    """CPLD 侧命令同样过三道自证：写错工具名 / 漏占位符都当场拒绝。"""
    foreign = _linkdata(cpld="storcli64 /c{c_index} download cpld file={remote_fw}")
    reason = foreign.flash_command_rejected(component=Component.CPLD)
    assert reason is not None and "不是本 Adapter 的工具" in reason, reason

    no_file = _linkdata(cpld="ps3cli /c{c_index} download cpld")
    reason2 = no_file.flash_command_rejected(component=Component.CPLD)
    assert reason2 is not None and "remote_fw" in reason2, reason2


def test_actual_version_reads_the_field_of_the_selected_component() -> None:
    """组件决定读哪个字段 —— 拿固件版本比 CPLD 目标版本会让每次 CPLD 升级都假失败。"""
    # 用真的 ``Device``（``model_construct`` 只跳过与版本映射无关的必填字段）：
    # 「组件 → 版本字段」的唯一实现是 ``Device.version_of``，stub 会把这层测成假的。
    device = Device.model_construct(
        cpld_version="V18", firmware_version="2.10.0.6", firmware_version_canonical=None
    )
    assert VerifyEngine._actual_version(device, component=Component.CPLD) == "V18"
    assert VerifyEngine._actual_version(device, component=Component.FIRMWARE) == "2.10.0.6"
    assert VerifyEngine._actual_version(device) == "2.10.0.6"

    missing = Device.model_construct(
        cpld_version=None, firmware_version="2.10.0.6", firmware_version_canonical=None
    )
    assert VerifyEngine._actual_version(missing, component=Component.CPLD) is None
