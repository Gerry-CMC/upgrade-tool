"""V1.25：Broadcom RAID 健康判定必须取**权威字段** ``Controller Status``。

**现场（2026-10-06，srv-001 ``MegaRAID 9560-8i 4GB``）**：``Controller Status = Optimal``
的**健康**卡被判成 ``REBUILDING`` → 预检 ``ARRAY_DEGRADED`` 软阻断 → 连续三次 Job
（``JOB-20261006T003638`` / ``T004054`` / ``T004440``）全部 ``BLOCKED``，
症状正是"卡扫得出来、一台都刷不动"。两条误判来源都在 ``storcli64 /c0 show all`` 里：

* ``Force Rebuild = Yes`` —— "这张卡**支持**强制重建"的**能力声明**；
* ``Failed to get lock key on bootup = No`` —— 字段名带 "Failed"，但取值是否定，
  说的是"**没有**失败"。

旧实现把整段文本（剔掉少数旋钮行后）拿去做 ``"rebuild" in text`` 之类的关键字扫描，
"剔词表"永远追不上厂商新增的字段名 —— 所以结构性修法是**权威字段优先**
（``linkdata/raid.py`` 早已这么做），关键字扫描只作兜底。

同时钉住 ``ARRAY_DEGRADED`` 的**阻断消息**：它曾把 ``Device.display_label``
（方法）当字符串插进 f-string，界面/报告里出现
``<bound method Device.display_label of Device(…)`` —— 一条看不懂的失败原因。
"""

from __future__ import annotations

import pytest

from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter, _health_detail
from firmware_manager.constants import ErrorCode, HealthStatus
from firmware_manager.core.preflight.checks import PreflightEngine

pytestmark = pytest.mark.failure_scenario

#: 现场原文（``JOB-20261006T004440`` 的 ``storcli64 /call show all`` 里 Controller 0 那段，
#: 按行摘录，字段名与取值逐字保留 —— 夹具失真就测不出这次的问题）。
_REAL_9560_8I = """\
Controller = 0
Status = Success
Description = None


Basics :
======
Controller = 0
Model = MegaRAID 9560-8i 4GB
Serial Number = SPE1027088
SAS Address = 500062b21cf1ff80
PCI Address = 00:42:00:00


Version :
=======
Firmware Package Build = 52.37.0-6663
Firmware Version = 5.370.02-4276
PSOC FW Version = 0x0012


Supported Adapter Operations :
============================
Rebuild Rate = Yes
CC Rate = Yes
Force Rebuild = Yes
Support Shield State = Yes
Support Degraded Media = No


Policies :
========

Policies Table :
==============

------------------------------------------------
Policy                          Current Default
------------------------------------------------
Rebuild Rate                    30 %    30%
Check Consistency Rate          30 %    30%
------------------------------------------------
Flush Time(Default) = 4s
Auto Rebuild = On
Maintain PD Fail History = On


Status :
======
Controller Status = Optimal
Memory Correctable Errors = 0
BBU Status = NA
PD Firmware Download in progress = No
Failed to get lock key on bootup = No
A rollback operation is in progress = No
Current Personality = RAID-Mode
"""


def _without_controller_status(text: str) -> str:
    """拿掉权威字段 —— 逼出"关键字兜底"那条路径。"""
    return "\n".join(line for line in text.splitlines() if "Controller Status" not in line)


# ---------------------------------------------------------------------- #
# 1. 健康判定：权威字段优先
# ---------------------------------------------------------------------- #
def test_the_real_9560_8i_is_optimal() -> None:
    """现场那张卡是 ``Controller Status = Optimal`` —— 必须判 OPTIMAL。"""
    assert BroadcomRAIDAdapter.map_health(_REAL_9560_8I) is HealthStatus.OPTIMAL, (
        "能力行 Force Rebuild = Yes / 否定行 Failed to get lock key … = No "
        "把它判成 REBUILDING 会让健康卡被 ARRAY_DEGRADED 软阻断（现场三次 Job 全 BLOCKED）"
    )


def test_health_detail_reports_the_controller_status_not_the_command_status() -> None:
    """明细必须是 ``Optimal``，不是命令级的 ``Success``（否则界面自相矛盾）。"""
    assert _health_detail(_REAL_9560_8I) == "Optimal"


def test_fallback_path_is_not_fooled_by_capability_or_negated_lines() -> None:
    """拿不到 ``Controller Status`` 时，兜底扫描也不能被能力行 / 否定行带偏。

    这条是**旧实现必红的**负向对照：旧代码在这段文本上返回 ``REBUILDING``。
    """
    text = _without_controller_status(_REAL_9560_8I)

    health = BroadcomRAIDAdapter.map_health(text)

    assert health is HealthStatus.OPTIMAL, (
        "Force Rebuild = Yes 是能力声明、Support Degraded Media = No 是否定取值，"
        f"都不该成为坏状态的证据；实际得到 {health.value}"
    )


def test_a_negated_failure_line_alone_is_not_a_failure() -> None:
    """``Failed to get lock key on bootup = No`` 说的是"没有失败"。"""
    assert (
        BroadcomRAIDAdapter.map_health("Failed to get lock key on bootup = No\nStatus = Success\n")
        is HealthStatus.OPTIMAL
    )


def test_a_status_word_without_a_keyword_is_still_recognised() -> None:
    """``Offline`` 没有 ``rebuild`` / ``degraded`` / ``failed`` 关键字可循。

    它靠 ``Controller Status`` 字段认出来 —— 这也正是"权威字段"那一档的价值：
    厂商换一个词，关键字扫描就瞎了，字段仍在。
    """
    assert BroadcomRAIDAdapter.map_health("Controller Status = Offline\n") is HealthStatus.FAILED


def test_a_degraded_virtual_drive_is_not_masked_by_an_optimal_controller() -> None:
    """``Controller Status`` 只描述**控制器自身**；VD 降级照样要判出来。

    这条钉住判定顺序：坏信号优先于权威字段。反过来（字段优先）会让
    "控制器 Optimal + 阵列 Dgrd" 被放行 —— 那才是 §17.1 阵列门槛真正要拦的场景。
    """
    text = (
        "Controller Status = Optimal\n"
        "\n"
        "Virtual Drives :\n"
        "================\n"
        "0/0 RAID1 Dgrd RW\n"
        "VD0 State = Degraded\n"
    )

    assert BroadcomRAIDAdapter.map_health(text) is HealthStatus.DEGRADED


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Controller Status = Optimal\n", HealthStatus.OPTIMAL),
        ("Controller Status = Degraded\n", HealthStatus.DEGRADED),
        ("Controller Status = Rebuild\n", HealthStatus.REBUILDING),
        ("Controller Status = Failed\n", HealthStatus.FAILED),
        # 认不出的取值 fail-closed（UNKNOWN ∈ UNHEALTHY_ARRAY_STATES）
        ("Controller Status = Needs Attention\n", HealthStatus.UNKNOWN),
        # 真正的阵列状态仍然要认出来
        ("VD0 State = Degraded\n", HealthStatus.DEGRADED),
        ("VD0 State = Rebuilding\n", HealthStatus.REBUILDING),
    ],
)
def test_health_mapping_keeps_its_teeth(text: str, expected: HealthStatus) -> None:
    """修的是误判，不是"把判定放松" —— 真降级 / 真重建照样要判出来。"""
    assert BroadcomRAIDAdapter.map_health(text) is expected


# ---------------------------------------------------------------------- #
# 2. 预检：降级阵列**只记告警，不再阻断**（V1.25 用户口径"允许降级操作"）
# ---------------------------------------------------------------------- #
def test_degraded_device_is_a_warning_not_a_block(device_factory) -> None:
    """真降级仍然会被报出来（软阻断 → 告警），但**不拦路**，且消息要能看懂是哪张卡。"""
    device = device_factory(
        health=HealthStatus.DEGRADED,
        pci_address="0000:42:00.0",
        controller_index_raw="c0",
    ).model_copy(update={"health_detail": "Degraded"})

    result = PreflightEngine._check_array_health(device=device)

    assert result is not None
    assert result.error_code is ErrorCode.ARRAY_DEGRADED
    assert "0000:42:00.0 (c0)" in result.message, (
        "告警消息必须给出 BDF 定位（Device.display_label 是**方法**，漏了括号就会"
        f"打印成 <bound method …>）；实际：{result.message}"
    )
    assert "bound method" not in result.message


def test_array_degraded_no_longer_blocks_the_preflight(settings_path) -> None:
    """错误码分级本身就是"不再阻断"的判据（引擎按 §19.3 字典分组）。"""
    from firmware_manager.config import load_settings
    from firmware_manager.constants import ERROR_CODES, BlockingLevel
    from firmware_manager.core.preflight.checks import _item

    spec = ERROR_CODES[ErrorCode.ARRAY_DEGRADED]
    assert spec.blocking is BlockingLevel.WARNING, (
        "ARRAY_DEGRADED 必须是 WARNING —— 是 SOFT 就会被 report.blocked 拦下"
    )

    item = _item("array_health", ErrorCode.ARRAY_DEGRADED, detail="阵列状态 Degraded")
    engine = PreflightEngine(settings=load_settings(settings_path))
    report = engine._group([item], frozenset())

    assert report.warnings and not report.blocked
    assert "告警" in report.describe()


def test_healthy_device_passes_the_array_gate(device_factory) -> None:
    device = device_factory(health=HealthStatus.OPTIMAL)

    assert PreflightEngine._check_array_health(device=device) is None


# ---------------------------------------------------------------------- #
# 3. 刷写后的健康判据：降级不再判失败（否则"成功刷完"会以失败收场）
# ---------------------------------------------------------------------- #
def _task():
    from firmware_manager.core.models.task import UpgradeTask

    return UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20261006T004440-GERRY-PC-001",
        host_id="srv001",
        device_id="d-0000_3b_00_0",
    )


@pytest.mark.parametrize(
    ("health", "expected"),
    [
        (HealthStatus.OPTIMAL, True),
        (HealthStatus.UNKNOWN, True),
        (HealthStatus.REBUILDING, True),
        # V1.25：降级阵列上刷固件是操作员显式接受的场景，不能把成功报成失败
        (HealthStatus.DEGRADED, True),
        # 但"刷完立刻 Failed"是另一回事 —— 那是刷坏了的强信号，保留判失败
        (HealthStatus.FAILED, False),
    ],
)
def test_post_flash_health_verdict(device_factory, health: HealthStatus, expected: bool) -> None:
    from firmware_manager.core.verify.verifier import VerifyEngine

    device = device_factory(health=health)

    assert VerifyEngine._health_not_worse(device, _task()) is expected
