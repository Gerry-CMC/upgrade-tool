"""GUI 展示层：**纯**的常量、词表与格式化函数（无窗口状态、无 Qt 控件操作）。

**为什么单独拆出来**（V1.13 模块化，见 ``gui/main.py`` 的类 docstring）：

``gui/main.py`` 曾是单文件 8800+ 行，里面混着三类东西 ——

1. **展示词表与格式化**（本模块）：状态名 → 中文、动作 → 中文、耗时格式化、
   失败明细 → 两列结论……它们**不依赖任何窗口状态**，是纯粹的函数；
2. 界面装配（页签布局、控件状态联动）；
3. 流程接力（一键升级的四步串联、Worker 回调、快照轮询）。

第 2、3 类必须留在 ``MainWindow`` 里（它们本质上就是\"这个窗口的状态机\"），
但第 1 类留在那里只有一个后果：**想验证\"SUCCESS 显示成升级成功\"也得起一个
QApplication**，于是词表漂了没人发现。拆出来之后，本模块可以脱离 Qt 直接 import
与单测，``gui/main.py`` 只负责把它们接到控件上。

**向后兼容**：``gui/main.py`` 仍然把本模块的名字全部重新导出（``from
gui.presentation import ...``），所以 ``from gui.main import _exec_state_label``
这类既有调用点与用例**一个都不用改**。
"""

from __future__ import annotations  # noqa: I001

import re
import sys
from pathlib import Path

from firmware_manager.constants import (
    DEFAULT_REBOOT_TIMEOUT_SECONDS,
    MANUAL_INTERVENTION_FINAL_STATES,
)
from firmware_manager.core.models.remote_event import STAGE_LABEL

# 时长格式化（"900" → "15 分钟"）的**唯一实现**在 Core 的 estimates；展示层只是引用，
# 不另写一份把 15 分钟说成"900 秒"的措辞。
from firmware_manager.estimates import format_duration

# 「这台机器压根没连上」的错误码集合**只有一个定义处**（Core 的
# ``product_scope.CONNECT_ERROR_CODES``）—— CLI 的 scan / plan / distribute
# 与这里的「主机」页列、计划剔主机走的是同一份判据。
# 用别名导入而不是赋值一个新名字：本模块的模块级名字会被
# ``test_gui_presentation.py`` 逐个要求再导出，多一个名字就多一份维护面。
from firmware_manager.product_scope import CONNECT_ERROR_CODES as _CONNECT_ERROR_CODES

# 自由文本脱敏（日志 / 向导 / 弹窗 / CLI 共用）的**唯一实现**在 Core 的
# ``product_scope``（CLI ``scan`` 与界面走同一份口径，避免两边各写一份漂开）。
# 这里以 ``_`` 前缀别名再导出，``gui.main`` 仍从本模块取用，既有调用点零改动。

from firmware_manager.product_scope import (
    VendorLogMask as VendorLogMask,
)
from firmware_manager.product_scope import (
    build_vendor_log_mask as _build_vendor_log_mask,  # noqa: F401
)
from firmware_manager.product_scope import (
    mask_display_label as _mask_display_label,  # noqa: F401
)
from firmware_manager.product_scope import (
    mask_vendor_names as _mask_vendor_names,  # noqa: F401
)

#: 推进链（§14 主干），与 ``MainWindow._exec_percent`` 同序。
#: 只为"进度百分比"服务，**不是**状态机的一部分 —— 状态机在 Core。
_FORWARD_CHAIN: tuple[str, ...] = (
    "PENDING",
    "CONNECTING",
    "DISCOVERING",
    "MATCHING",
    "PLAN_GUARD",
    "PREFLIGHT",
    "DEVICE_LOCK_ACQUIRE",
    "BACKUP",
    "UPLOADING",
    "UPLOAD_VERIFY",
    "FLASH_BOUNDARY",
    "UPGRADING",
    # 挂起点：flash 已成功但还没重启激活 —— 排在 UPGRADING 之后、验证之前，
    # 于是进度高于"刷写中"、又停在 100% 之下（重启完并验证通过才算完成）。
    "REBOOT_PENDING",
    "REBOOT_DECISION",
    "DEVICE_PRESENCE_PROBE",
    "VERIFYING",
)

#: 判定"这台已经刷写完了"的百分比门槛（进度条的分子用）。
#:
#: ``_exec_percent`` 在 ``UPGRADING`` 处就给出 ≥80%，所以 80 正好是"flash 已下发并
#: 返回"的门槛：之后的等待重启 / 重启中 / 校验中都算已刷写，只有刷写前的阶段
#: （``REBOOT_DECISION`` 之前、含 ``UPLOADING`` 的 53%）不算。
#: 现场口径："第一张卡刷写结束后要显示 1/2"，而不是等它重启校验完才动。
_FLASH_DONE_PERCENT = 80

#: 已越过 FLASH_BOUNDARY 的中间态（回滚各阶段也算在内）。
_POST_FLASH_STATES: frozenset[str] = frozenset(
    {
        "FLASH_BOUNDARY",
        "UPGRADING",
        "UPGRADE_FAILED",
        "REBOOT_PENDING",
        "REBOOT_DECISION",
        "REBOOT_RISK_CONFIRM",
        "REBOOTING",
        "WAIT_REBOOT",
        "RECONNECT",
        "DEVICE_PRESENCE_PROBE",
        "DEVICE_LOST_PROBE",
        "VERIFYING",
        #         "ROLLBACK_DECISION",
        #         "ROLLBACK_PRECHECK",
        #         "ROLLBACK_UPLOADING",
        #         "ROLLBACK_EXECUTING",
        #         "ROLLBACK_VERIFYING",
    }
)

#: 已下发重启动作的中间态（用于\"重启已发出、还没回来\"的口径）。
_REBOOT_ISSUED_STATES: frozenset[str] = frozenset(
    {
        "REBOOTING",
        "WAIT_REBOOT",
        "RECONNECT",
        "DEVICE_PRESENCE_PROBE",
        "DEVICE_LOST_PROBE",
        "VERIFYING",
        "DEVICE_LOST",
        #         "ROLLBACK_DECISION",
        #         "ROLLBACK_PRECHECK",
        #         "ROLLBACK_UPLOADING",
        #         "ROLLBACK_EXECUTING",
        #         "ROLLBACK_VERIFYING",
    }
)

#: 重启期状态的**推进先后**（同机兄弟卡据此跟上"当前那一段"，而不是硬编成重启第一段）。
#: ``WAIT_REBOOT`` 与 ``RECONNECT`` 同属"已确认断电/正在回连"，取任一即可。
_REBOOT_PHASE_RANK: dict[str, int] = {
    "REBOOTING": 0,
    "WAIT_REBOOT": 1,
    "RECONNECT": 1,
}

#: 计划动作（Device 页动作下拉的可选值，§11.3 可编辑边界：仅 UPGRADE/SKIP）。
_EDITABLE_ACTIONS = ("UPGRADE", "SKIP")
#: 界面上的非 UPGRADE 动作（只展示，不允许改进去 —— 它们由 Core 判定）。
_READONLY_ACTIONS = ("BLOCK", "NO_MATCH", "UNSUPPORTED")

#: 任务 FSM 状态 → 展示用中文（『任务执行』页签专用）。
#: Core 写出的状态名是英文常量，照搬过来用户看不懂；
#: 而 Core 的判定只看英文字符，所以这里是**单边翻译**（CN→EN 永远不会发生）。
#:
#: ⚠️ 这张表**不是** :data:`~firmware_manager.constants.FINAL_STATE_ZH` 的重复，
#: 也**不该**合并：这里是一套"理想化的阶段名"（``DONE`` / ``FLASHING`` /
#: ``PRECHECK``…），与 Core 真实的 ``TaskFsmState`` / ``FinalState`` 取值
#: （成功叫 ``SUCCESS`` 不叫 ``DONE``，另有 ``NO_MATCH`` / ``STALE_PLAN`` 等出口）
#: **键集不重合**。同名的 ``FAILED`` 在两边的语义也不同（此处是"阶段失败"，
#: Core 那边是"升级失败"这个终态）。真实 FSM 取值的翻译在下面的
#: :data:`_FSM_STATE_LABEL` 里补齐 —— 2026-09-30 体检曾把这一条报成"标签表漂移"，
#: 记录在此免得下次重复排查。
_STATE_LABEL: dict[str, str] = {
    "PENDING": "等待中",
    "DISCOVERING": "发现中",
    "DISCOVERY_DONE": "发现完成",
    "PRECHECK": "预检中",
    "PRECHECK_DONE": "预检完成",
    "BACKUP": "备份中",
    "BACKUP_DONE": "备份完成",
    "FLASHING": "刷写中",
    "VERIFYING": "验证中",
    "VERIFY_DONE": "验证完成",
    #     "ROLLING_BACK": "正在回滚",
    "DONE": "成功",
    "SKIPPED": "已跳过",
    "FAILED": "失败",
    "ABORTED": "已中止",
    "BLOCKED": "已阻断",
    #     "ROLLBACK_FAILED": "回滚失败",
    #     "ROLLBACK_VERIFY_MISMATCH": "回滚校验不符",
    "DEVICE_LOST": "设备丢失",
    "HOST_UNREACHABLE": "主机不可达",
}

#: ``TaskStage`` 值 → 步骤中文名（事件流里"扫描设备 / 传送固件"这些步骤名）。
#: 词汇表**唯一来源**是 Core 的 :data:`~firmware_manager.core.models.remote_event.STAGE_LABEL`，
#: 此处只是本地引用，避免展示层与 Core 各写一份、改了一处另一处不动。
_STAGE_EVENT_LABEL: dict[str, str] = dict(STAGE_LABEL)

#: Core 实际写出的 FSM 终态 / FinalState 名 → 中文（『任务执行』页签的**补充词表**）。
#: :data:`_STATE_LABEL` 里是一套理想化的阶段名（DONE / FLASHING / PRECHECK…），
#: 与 Core 的 ``TaskFsmState`` / ``FinalState`` 真实取值并不重合（例如成功是
#: ``SUCCESS`` 而非 ``DONE``，还有 ``NO_MATCH`` / ``UNSUPPORTED`` / ``STALE_PLAN`` 等出口）。
#: 因为 ``progress.json`` 写侧从未接入，这套偏差以前从未被真正跑到；如今由
#: ``task_done`` 驱动的实数据会带这些真名，故单列一张表补齐翻译，
#: **不改** :data:`_STATE_LABEL` 本身（它的键集有测试守者）。
_FSM_STATE_LABEL: dict[str, str] = {
    "SUCCESS": "升级成功",
    #     "ROLLBACK_SUCCESS": "已回滚",
    "NO_MATCH": "无匹配固件",
    "UNSUPPORTED": "不支持的设备",
    "STALE_PLAN": "计划过期",
    "FAILED_CONNECT": "连接失败",
    "FAILED_DISCOVERY": "发现失败",
    "UPGRADING": "刷写中",
    "UPGRADE_FAILED": "刷写失败",
    #     "ROLLING_BACK": "正在回滚",
    "CANCELLED": "已取消",
    # 非终态挂起点：本机 flash 已成功，等同主机其他设备收口后统一重启。
    # 显示为「等待重启」而非"主机不可达"——不把"还没到重启那一步"显示成故障。
    "REBOOT_PENDING": "等待重启",
    "REBOOTING": "重启中",
    "WAIT_REBOOT": "重启中",
    "RECONNECT": "重启中",
    # ---- 主干上的中间态（Core 的 TaskFsmState 真实取值）----
    # 少了它们时，状态列会直接显示 CONNECTING / UPLOADING 这类英文常量。
    "CONNECTING": "连接中",
    "DISCOVERING": "发现设备",
    "MATCHING": "匹配固件",
    "PLAN_GUARD": "校验计划",
    "PREFLIGHT": "预检中",
    "DEVICE_LOCK_ACQUIRE": "申请设备锁",
    "BACKUP": "备份中",
    "UPLOADING": "传送中",
    "UPLOAD_VERIFY": "校验传送",
    "FLASH_BOUNDARY": "即将刷写",
    "REBOOT_DECISION": "判断是否重启",
    "REBOOT_RISK_CONFIRM": "确认重启风险",
    "AWAIT_MANUAL": "等待人工处置",
    "DEVICE_PRESENCE_PROBE": "探测设备",
    "DEVICE_LOST_PROBE": "确认设备丢失",
    "VERIFYING": "验证中",
    # ---- 回滚链路各阶段 ----
    #     "ROLLBACK_DECISION": "评估回滚",
    #     "ROLLBACK_PRECHECK": "回滚预检",
    #     "ROLLBACK_UPLOADING": "回滚传送中",
    #     "ROLLBACK_EXECUTING": "回滚刷写中",
    #     "ROLLBACK_VERIFYING": "回滚校验中",
}


#: 本机声明「AC 完全掉电」时，**等待现场的这三个状态**都不是"重启中"。
#:
#: ``REBOOTING`` / ``WAIT_REBOOT`` / ``RECONNECT`` 在自动重启与断电冷启动里
#: 确实是"平台已下发命令、等机器回环"；但 AC 完全掉电**平台一条命令都不下发**
#: （见 ``runner._issue_reboot`` 的 AC 分支），掉电时刻由现场决定 —— 此时把它说成
#: 「重启中」与事实相反，会让人以为工具会自己把机器弄起来。
#:
#: ⚠️ 这三个状态在这条路径上**语义不同**，文案必须分开（2026-10-24 现场
#: JOB-20261024T010313）：Core 的下行门观测到离线之后才把任务推进到 ``WAIT_REBOOT``，
#: 于是 ``REBOOTING`` = "还在等现场拔电"、``WAIT_REBOOT`` / ``RECONNECT`` = "已确认
#: 断电，等系统起来"。合成一个「等待AC掉电」时，现场拔完电只看到一个不断增长的秒表，
#: 无从判断工具是否已经看见掉电 —— 也就不知道该不该上电。
_AC_WAIT_STATES: frozenset[str] = frozenset({"REBOOTING", "WAIT_REBOOT", "RECONNECT"})

#: 仍在**等现场拔电**的那一段。
_AC_DOWN_STATES: frozenset[str] = frozenset({"REBOOTING"})

#: **已确认断电**、等系统起来的那一段（Core 在此重新起算满额预算）。
_AC_BOOT_STATES: frozenset[str] = frozenset({"WAIT_REBOOT", "RECONNECT"})

#: AC 掉电等待期间状态列的文案（**只**在本机声明 AC 完全掉电时用）。
#: 两段必须分开，见上。
_AC_WAIT_LABEL = "等待AC掉电"
_AC_BOOT_LABEL = "等待系统启动"

#: 状态 → 该段文案（键集 = :data:`_AC_WAIT_STATES`）。
_AC_STATE_LABELS: dict[str, str] = {
    "REBOOTING": _AC_WAIT_LABEL,
    "WAIT_REBOOT": _AC_BOOT_LABEL,
    "RECONNECT": _AC_BOOT_LABEL,
}


def _exec_state_label(state: str, *, ac_power_off: bool = False) -> str:
    """状态名 → 中文：先查理想词表，再查 Core 真实名，都没有则原样返回。

    ``ac_power_off=True``：本机按「AC 完全掉电」走 —— 重启三态按**所在段**分别显示成
    「等待AC掉电」（还没拔电）或「等待系统启动」（已确认断电）。**判据由调用方给**
    （计划条目的 ``ac_power_cycle_after_upgrade``），本函数仍是纯函数、仍可脱离 Qt 单测；
    不带这个关键字时行为与之前逐字一致。
    """
    upper = str(state or "").upper()
    if ac_power_off and upper in _AC_WAIT_STATES:
        return _AC_STATE_LABELS[upper]
    return _STATE_LABEL.get(upper) or _FSM_STATE_LABEL.get(upper) or str(state or "—")


def _ac_power_off_budget_text(seconds: int, *, with_seconds: bool = True) -> str:
    """等待预算的**人话**：``900`` → ``"15 分钟（900 秒）"``。

    为什么不直接用 :func:``format_duration``：它给的是"15 分"，放进"等拔电预算 15 分"
    这种句子里读不成话。秒数**照抄配置**、不做"约 15 分钟"的圆整 —— 现场要拿它跟
    ``timeout.ac_power_off_timeout`` / ``timeout.reboot_timeout`` 对账，而 Core 的 AC 提示
    （``activation.ac_power_off_notice``）也是按秒说的。不是整分钟时退回
    :func:``format_duration``，仍然是同一处实现。
    """
    total = max(0, int(seconds))
    unit = f"{total // 60} 分钟" if total and total % 60 == 0 else format_duration(total)
    return f"{unit}（{total} 秒）" if with_seconds else unit


def _ac_power_off_wait_hint(
    ac_power_off_timeout_seconds: int,
    reboot_timeout_seconds: int | None = None,
) -> str:
    """AC 掉电等待的**口径说明**（状态列 tooltip / 底部指标位通用）。

    必须一次说清四件事：平台不下发任何命令、**两段独立预算且两段的数可能不同**、
    现场该做什么、看到什么就说明可以上电。

    ``reboot_timeout_seconds`` 不传时按 ``constants.DEFAULT_REBOOT_TIMEOUT_SECONDS``
    （等回环那一段的预算，与 Core 同源）。**两段不再同额**（2026-10-27）：默认等拔电
    60 分钟 / 等回环 15 分钟 —— 拔电是人的动作，回环是机器的事；只报一个数会让人以为
    调大拔电预算把回环等待也放宽了。
    """
    reboot = (
        DEFAULT_REBOOT_TIMEOUT_SECONDS
        if reboot_timeout_seconds is None
        else int(reboot_timeout_seconds)
    )
    down_budget = _ac_power_off_budget_text(ac_power_off_timeout_seconds)
    boot_budget = _ac_power_off_budget_text(reboot)
    worst = _ac_power_off_budget_text(
        max(0, int(ac_power_off_timeout_seconds)) + max(0, reboot), with_seconds=False
    )
    return (
        "本机固件要求 AC 完全掉电才生效：平台**不下发任何重启/冷启动命令**，"
        "请立即拔掉/切断主机全部 AC 输入，彻底断电后再上电。\n"
        f"等拔电预算 {down_budget}；一旦观测到主机离线（= 现场已拔电），"
        f"改按等回环预算 {boot_budget} **重新起算满额**，两段各自独立 —— 最坏总时长约 {worst}。\n"
        f"状态列会从「{_AC_WAIT_LABEL}」变成「{_AC_BOOT_LABEL}」："
        "看到后者即表示工具已确认断电，可以上电了。"
    )


def _ac_power_off_elapsed_text(
    elapsed_seconds: float,
    ac_power_off_timeout_seconds: int,
    reboot_timeout_seconds: int | None = None,
    hosts: int = 1,
    *,
    down: int = 0,
    booting: int = 0,
) -> str:
    """AC 掉电等待的「已等待」文案（**按段**说清现在在等什么）。

    ``down`` / ``booting``：分别有多少台主机**还在等拔电**／**已确认断电、等系统起来**。
    段别决定这一行报哪一段的上限：两段的预算不同（默认 60 分钟 / 15 分钟，见
    :func:`_ac_power_off_wait_hint`），混报成一个数就会让现场拿错尺子量。

    为什么必须分段（2026-10-24 现场 JOB-20261024T010313）：两段共用一个"已等待"时，
    现场拔完电只看到一个不断增长的数，**分不清"工具还没看见掉电"与"已经看见、正在等
    系统起来"** —— 而这两件事的处置完全相反（继续等 vs 立刻上电）。

    **刻意不显示"剩余"**：第二段预算的起点是"观测到主机离线"，那一刻发生在工具侧
    （``_wait_until_reachable`` 的下行门）—— 界面在 Core 换挡前无从得知，硬编一个
    倒计时会在拔电后立刻算错（用户口径：走过去拔电的时间不该吃掉等开机的时间）。
    显示"已等待 + 每段上限"是界面**能诚实地回答**的那部分。
    """
    reboot = (
        DEFAULT_REBOOT_TIMEOUT_SECONDS
        if reboot_timeout_seconds is None
        else int(reboot_timeout_seconds)
    )
    waited = format_duration(max(0.0, float(elapsed_seconds)))
    down_budget = _ac_power_off_budget_text(ac_power_off_timeout_seconds, with_seconds=False)
    boot_budget = _ac_power_off_budget_text(reboot, with_seconds=False)
    lead = f"{max(int(hosts), 1)} 台主机 · " if int(hosts) > 1 else ""
    if down and booting:
        lead += f"等拔电 {down} / 等启动 {booting}，最早"
        limit = f"等拔电上限 {down_budget} / 等启动上限 {boot_budget}"
    elif down:
        lead += "等拔电："
        limit = f"等拔电上限 {down_budget}"
    elif booting:
        lead += "已确认断电，等系统启动："
        limit = f"等启动上限 {boot_budget}"
    else:
        limit = f"等拔电上限 {down_budget} / 等启动上限 {boot_budget}"
    return f"{lead}已等待 {waited}（{limit}）"


#: 计划动作（``PlanAction``）→ 界面中文。
#: **只用于显示**：回写计划文件时仍是英文原值（Core 只认 ``UPGRADE`` / ``SKIP``）。
#: 与状态名一样是「单边翻译」——中文永远不会被当成英文常量读回。
_ACTION_LABEL: dict[str, str] = {
    "UPGRADE": "升级",
    "SKIP": "跳过",
    "BLOCK": "阻断",
    "NO_MATCH": "无匹配固件",
    "UNSUPPORTED": "不支持",
}

#: ``RiskLevel`` → 中文。
_RISK_LABEL: dict[str, str] = {"HIGH": "高", "MEDIUM": "中", "LOW": "低"}

#: ``RollbackPath`` → 中文（回滚三级退化表，§10.3）。
# _ROLLBACK_PATH_LABEL: dict[str, str] = {
#     "BACKUP_BANK": "切换备份镜像",
#     "REPO_IMAGE": "仓库镜像重刷",
#     "DUMPED_IMAGE": "转储镜像重刷",
#     "NONE": "无（人工处置）",
# }


def _action_label(action: object) -> str:
    """计划动作 → 中文（未登记的原样返回，不猜）。"""
    text = str(action or "")
    return _ACTION_LABEL.get(text.upper()) or text


def _risk_label(risk: object) -> str:
    """风险等级 → 中文（``high`` / ``medium`` / ``low``）。"""
    text = str(risk or "")
    return _RISK_LABEL.get(text.upper()) or text


def _device_type_label(kind: object) -> str:
    """设备类型 → 显示名（``raid`` → ``RAID``，``switch`` → ``PCIe Switch``）；未知原样返回。

    展示口径与产品表下拉（:meth:`ProductModel.label`）共用 Core 的
    :func:`firmware_manager.catalog.device_type_display`，不在展示层另写一份，
    避免"下拉里叫 PCIe Switch、设备表里又叫 SWITCH"的对不上。
    """
    from firmware_manager.catalog import device_type_display

    return device_type_display(kind)


def _error_code_label(code: object) -> str:
    """错误码 → §19.3 的中文说明（``TOOL_MISSING`` → 「厂商工具不可用」）。

    **描述文字的唯一来源是 Core 的** :data:`~firmware_manager.constants.ERROR_CODES`
    —— 界面再抄一份措辞，两次改动就会对不上。未登记的码原样返回（不猜一个说法），
    这样现场截屏时至少还能看到码本身，好过显示成"—"。
    """
    text = str(code or "").strip()
    if not text:
        return ""
    try:
        from firmware_manager.constants import ERROR_CODES, ErrorCode

        spec = ERROR_CODES.get(ErrorCode(text.upper()))
    except (ImportError, ValueError):
        return text
    return spec.description if spec is not None else text


#: 需人工介入的最终态（§29 干预入口：这些设备要有人去看）。
#:
#: **从 Core 的** :data:`~firmware_manager.constants.MANUAL_INTERVENTION_FINAL_STATES`
#: **派生**，不再在展示层另写一份（2026-10-03 修复）。
#: 旧实现手写 ``{DEVICE_LOST, HOST_UNREACHABLE}`` 且注释掉了 ``ROLLBACK_FAILED``，
#: 但**漏了 ``FAILED``** —— 于是同一台"越过刷写边界后失败"的设备，
#: Dashboard 卡片把它算进"待人工处置 N 台"，表格里那一行却**不标红**，
#: 现场看到的是"说有 N 台，翻遍表格找不到是哪几台"。
_MANUAL_FINAL_STATES = frozenset(state.value for state in MANUAL_INTERVENTION_FINAL_STATES)

#: 同一批终态的**展示名**。表格里比对的是单元格文本，而它现在已经是中文了；
#: 从英文原值派生而不是手写第二份集合，避免"翻译了一处、上色规则失配"。
_MANUAL_FINAL_LABELS = frozenset(_exec_state_label(state) for state in _MANUAL_FINAL_STATES)


#: 页签名称。**代码里一律按名字定位页签**（``MainWindow._goto_tab``），
#: 不写死索引 —— 页签增删过一次，写死的索引就会把"跳到升级 Job 页"跳成别的页。
_TAB_WIZARD = "升级配置"
_TAB_DASHBOARD = "Dashboard"
_TAB_HOSTS = "主机"
_TAB_DEVICES = "设备"
_TAB_JOBS = "升级 Job"
_TAB_LOG = "日志"
_TAB_EXECUTION = "任务执行"
#: 驱动页签（主机级：产品卡内核驱动的扫描/安装，与固件流程分开）。
_TAB_DRIVER = "驱动"

#: Job 聚合态（§13.1 ``JobStatus``）→ 中文。与 Task 的两张词表
#: （:data:`_STATE_LABEL` / :data:`_FSM_STATE_LABEL`）是**不同层级**：
#: Job 回答"这一整轮执行成什么样"，Task 回答"这张卡到哪一步"，
#: 同一个 ``FAILED`` 在两边语义不同，不得合并。
_JOB_STATUS_LABEL: dict[str, str] = {
    "PENDING": "待执行",
    "RUNNING": "执行中",
    "PARTIAL_SUCCESS": "部分成功",
    "SUCCESS": "成功",
    "FAILED": "失败",
    "ROLLBACK_IN_PROGRESS": "回滚中",
    "ROLLBACK_COMPLETED": "回滚完成",
    "ROLLBACK_FAILED": "回滚失败",
    "CANCELLED": "已取消",
}

#: Job 状态下色桶的展示名（汇总行与「查看全部」对话框的过滤下拉共用，
#: 与 :func:`_job_status_tone` 的返回值同一套键 —— 两处数字/颜色可对得上）。
_JOB_TONE_ORDER: tuple[str, ...] = ("success", "warn", "danger", "primary", "muted")
_JOB_TONE_LABEL: dict[str, str] = {
    "success": "成功",
    "warn": "部分成功",
    "danger": "失败",
    "primary": "进行中",
    "muted": "其他",
}

#: Dashboard「最近 Job」表显示的行数。旧实现把最多 200 条 Job 全文本
#: 倾泻在页面上：滚不完、不能点、状态没有颜色，而用户 90% 的场景只看
#: "最近几次跑成什么样" —— 更早的收进「查看全部」对话框。
_DASHBOARD_RECENT_JOBS = 12

#: Dashboard 单次拉取 Job 的上限（``list_jobs`` 的取数口径，「查看全部」
#: 对话框复用同一份缓存，不另读库）。
_DASHBOARD_JOBS_FETCH_LIMIT = 200


def _job_status_label(status: object) -> str:
    """Job 状态 → 中文；未登记的取值原样返回（看得见原值好过显示成"—"）。"""
    key = str(status or "").strip().upper()
    return _JOB_STATUS_LABEL.get(key, key or "—")


def _job_status_tone(status: object) -> str:
    """Job 状态 → 色桶键（``COLORS`` 的键：success/warn/danger/primary/muted）。

    回滚链路的三个态并入就近桶（回滚功能已停用，出现即异常，红/蓝足够）；
    ``CANCELLED`` / 未知态归 muted —— 取消不是故障，不该抢红色的注意力。
    """
    key = str(status or "").strip().upper()
    if key == "SUCCESS":
        return "success"
    if key == "PARTIAL_SUCCESS":
        return "warn"
    if key in {"FAILED", "ROLLBACK_FAILED"}:
        return "danger"
    if key in {"PENDING", "RUNNING", "ROLLBACK_IN_PROGRESS"}:
        return "primary"
    return "muted"


#: 『任务执行』页右侧「升级编排」面板的宽度上限（视口宽的占比）。
#: 定成比例而不是固定像素：大屏上固定上限会把面板白白卡窄，
#: 小屏上又要和中间的服务器表抢宽度。80% 是也留得住中间表的最小可读宽度。
_EXEC_RIGHT_PANE_MAX_RATIO = 0.8

#: 『任务执行』页右侧「升级编排」面板的**默认**宽度占比（未手动拖动时）。
#: 0.45 = 中间「批量升级任务」55% / 右侧「升级编排」45%；改这个值就能调默认比例。
_EXEC_RIGHT_PANE_DEFAULT_RATIO = 0.45

#: 三个默认路径（相对**仓库根**；见 :func:`resolve_default_path`）。
#: 有了默认值，用户就不必在启动后先当一次"文件选择器操作员"——
#: 主机清单尤其如此：日常改动走「编辑主机清单」/「上传 Excel」，根本不需要选路径。
_DEFAULT_SETTINGS = "config/settings.yaml"
_DEFAULT_INVENTORY = "inventory/hosts.yaml"
_DEFAULT_FIRMWARE = "firmware"

#: 日志归类里的"不指向具体主机"那一桶（配置、仓库、汇总类消息）。
_LOG_GLOBAL = "(全局)"

#: 日志视图里 ``MainWindow._log`` 打的时间戳前缀。剥前缀靠它，不再靠 ``split``
#: —— 后者遇到日志正文里自带 ``] ``（如 ``[172.16.0.3] ...``）会切错位置。
#: 第二个分支是历史 Job 行的 ``[MM-DD HH:MM:SS]``（见 :func:`_history_line_stamp`，
#: 历史任务可跨天故带日期）—— 不认它则点击回显剥不干净前缀。
_LOG_STAMP_RE = re.compile(r"^\[(?:\d{2}:\d{2}:\d{2}|\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] ")

#: 读历史 Job 日志时每个文件的尾部行数。现场日志动辄几十万行，整文件读入会让
#: 界面卡死；而用户要看的几乎总是"最后发生了什么"。
_LOG_TAIL_LINES = 2000

#: 每条远端命令前打的分隔线：让"这条命令从哪儿开始"在一屏流水里一眼可辨。
#: 与主机分桶标题（``──── 主机 ────``）用同一字符但形态不同（整条实线 vs 带标题），
#: 且分桶标题只在渲染时现加、不入分桶，故 ``_is_command_log_line`` 靠它
#: 前缀判定即可把分隔线留在"只看命令与输出"视图里。
_LOG_COMMAND_RULE = "────────────────────────────────────────"


def _remote_verdict(payload: dict) -> str:
    """一条远端命令的结论词（日志页那一列："成功 / 退出码 N / 超时 / 已提交 / 未安装"）。

    **为什么不能只看退出码**：工具探测命令一律以 ``|| echo fwmanager-tool-missing``
    收尾（见 ``firmware_manager/adapters/base.py`` 的 ``_TOOL_PROBE_MISSING``），
    目的正是让"目标机上没装这个工具"这件事**不以非零退出码出现**（否则界面上会打出
    「⚠ 失败原因：命令以退出码 1 结束」，而它本来就是预期结果）。
    代价是退出码恒为 0 —— 于是只看退出码就会把"探到没有"渲染成**「成功」**：
    现场日志里成片出现「成功 · test -x /tmp/fwmanager/dist/sas4ircu」，用户据此
    以为目标机上装了 ``sas4ircu``、甚至以为"配置里只写了 storcli64，为什么在用
    sas4ircu"（2026-09-27 现场反馈）。

    所以判据必须是"退出码 **+ 回执标记**"，与适配器侧的 ``_probe_echoed`` 同源。
    标记串本身从适配器模块取（**唯一定义处**），不在展示层重抄一份。

    ``payload`` 是 ``RemoteRecord.as_dict()`` 的形态（跨线程传 dict，§22）。
    """
    from firmware_manager.adapters.base import TOOL_PROBE_MISSING

    if bool(payload.get("timed_out")):
        return "超时"
    raw_code = payload.get("return_code")
    try:
        return_code = None if raw_code is None else int(raw_code)
    except (TypeError, ValueError):
        return_code = None
    if return_code is None:
        return "已提交"
    if TOOL_PROBE_MISSING in str(payload.get("output") or ""):
        return "未安装"
    return "成功" if return_code == 0 else f"退出码 {return_code}"


def _tail_lines(path: Path, *, limit: int = _LOG_TAIL_LINES) -> list[str]:
    """读文件末 ``limit`` 行（实现在 :func:`firmware_manager.logstore.log_manager.tail_lines_from_end`）。"""
    from firmware_manager.logstore.log_manager import tail_lines_from_end

    return tail_lines_from_end(Path(path), limit=limit)


def _history_line_stamp(line: str) -> tuple[str, str]:
    """历史日志文件的一行 → ``(展示时间戳, 剥掉原时间戳的行身)``。

    写侧日志文件里**只有"事件头行"自带 ISO 时间戳**
    （``[2026-10-03T06:15:31.614181+00:00] UPGRADE TASK-001 ...``），命令与输出
    的续行没有 —— 而实时视图每行都有 ``[HH:MM:SS]``。故载入时由调用方把
    头行的时间**延续**给其后无戳的续行（见 ``gui.main._load_history_job``），
    本函数只负责识别与换算。

    时间戳换算成**本地时区**的 ``MM-DD HH:MM:SS``：文件写的是 UTC，而实时
    日志与 Dashboard「创建时间」都是本地口径，不换算会出现同一界面两套时刻；
    带日期是因为历史任务可跨天。非头行 / 解析失败返回 ``("", 原文)``。
    """
    from datetime import datetime

    match = re.match(
        r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)\]\s*",
        line,
    )
    if match is None:
        return "", line
    try:
        local = datetime.fromisoformat(match.group(1).replace("Z", "+00:00")).astimezone()
    except ValueError:
        return "", line
    return local.strftime("%m-%d %H:%M:%S"), line[match.end() :]


def _project_roots() -> tuple[Path, ...]:
    """解析默认路径时按序尝试的根目录（去重，顺序即优先级）。

    两个候选覆盖两种启动方式：

    * ``python -m gui.main``（仓库根启动）→ ``Path.cwd()`` 命中；
    * 装了 console script 后从任意目录启动 → 回落到**源码所在目录**，
      这样双击图标也能自动找到 ``config/`` 与 ``inventory/``。

    ``Path.cwd()`` 放前面是刻意的：允许"换一份工作区"（把三件套拷到别处再启动）。
    """
    roots: list[Path] = []
    for root in (Path.cwd(), Path(__file__).resolve().parents[1]):
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def resolve_default_path(relative: str) -> Path:
    """默认路径：返回**真实存在**的那个候选；都不存在时退回相对当前目录的路径。

    退回相对路径而不是 ``None``：界面上要能看到"它打算去哪儿找"，
    否则用户只看到空框，不知道自己该填什么。
    """
    for root in _project_roots():
        candidate = root / relative
        if candidate.exists():
            return candidate
    return Path(relative)


def _doc_candidates(relative: str) -> tuple[Path, ...]:
    """随包文档（``快速上手_*.html`` 等）的候选路径，按优先级去重。

    **为什么不能只算 ``Path(__file__).parents[1] / relative``**：打包后**主模块**的
    ``__file__`` 不是 ``gui/main.py``。Nuitka 独立产物（``file_reference_mode=runtime``）
    里它直接是 exe 路径（``_app/FirmwareManager_v<版本>.exe``），``parents[1]``
    于是落到 ``_app`` 的**上一级**（交付目录顶层），而文档随 ``datas`` 收在 ``_app/``
    里 —— 表现就是打包版点「快速上手」弹"找不到文档"，源码运行却正常。

    所以候选按"程序的真实位置"取，顺序即优先级：

    1. ``sys.executable`` 所在目录 —— Nuitka 的 ``_app/``（exe 与随包数据同级）；
    2. ``sys._MEIPASS`` —— PyInstaller 6 的 ``_internal/``；
    3. 当前目录与源码根（``_project_roots()``）—— 仓库里直接跑、或把文档另拷一份。
    """
    roots: list[Path] = []

    def add(root: Path) -> None:
        root = Path(root)
        if root not in roots:
            roots.append(root)

    add(Path(sys.executable).resolve().parent)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        add(Path(meipass))
    for root in _project_roots():
        add(root)
    return tuple(root / relative for root in roots)


#: 动作列的列号（Device 页）。**别写死数字**：表头一改动列号就漂，
#: 而动作下拉是靠列号塞进 ``setCellWidget`` 的，漂了会静默读不到用户的选择。
#: 表头顺序见 :data:`_DEVICE_HEADERS`；有测试按表头名反查本常量，防止两边漂开。
#:
#: 列的选择口径（现场反馈后定的）：
#: * ``设备 ID`` 是内部派生主键（``d-0000_3b_00_0-<SN>``），对使用者毫无意义 ——
#:   他认机器只认 IP，所以换成 ``机器 IP``；device_id 本身改存 UserRole（见
#:   ``gui.main._ROLE_DEVICE_ID``），「保存计划」仍靠它定位条目。
#: * ``c#``（c0/c1）是厂商工具按 PCI 枚举顺序动态分配的逻辑索引，插拔即漂移，
#:   既不能当身份也不能当定位依据，只对排障有微弱价值 —— 整列移除。
_DEVICE_HEADERS: tuple[str, ...] = (
    "主机",
    "机器 IP",
    "BDF",
    "类型",
    "厂商 / 型号",
    "当前版本",
    "目标版本",
    "预估耗时",
    "动作",
    "风险",
    # 回滚功能已停用（2026-09-29）：不再显示「回滚路径」列。
    # "回滚路径",
    "原因",
)
_DEVICE_HOST_COLUMN = _DEVICE_HEADERS.index("主机")
_DEVICE_IP_COLUMN = _DEVICE_HEADERS.index("机器 IP")
_DEVICE_ACTION_COLUMN = _DEVICE_HEADERS.index("动作")

#: 「还没有生成计划」的占位。空字符串在表格里和"没扫到"长得一模一样，
#: 用户没法区分"工具没取到值"和"这一步还没做"。
_PENDING_PLAN = "待生成计划"

#: 第 2 步「回滚版本」下拉里的"不指定"占位项。用一个**明确的句子**而不是空串：
#: 空串在下拉里看不出来，用户会以为"这里坏了"。
# _NO_ROLLBACK_LABEL = "（不指定，按固件自带的回滚声明）"

#: 扫描出 0 台设备时的排障指引。"发现 0 个设备"不告诉人下一步该干什么，
#: 而这几条覆盖了现场的全部成因。顺序按"现场出现频率"排：
#: 连不上 → 缺工具 → **机器上压根没有卡** → 类型没实现。
_NO_DEVICE_HINT = (
    "没有发现任何设备。按可能性排查：\n"
    "  1) 连不上：看「主机」页的「SSH 状态」是不是「不可达」—— 鼠标停在该行能看到真实原因\n"
    "     （密码不对 / 地址不通 / 主机密钥变了），以及清单里的地址/账号/密码\n"
    "  2) 没工具：目标机没装厂商 CLI（storcli64 / ps3cli）\n"
    "     → 点「固件及工具传送」把工具送过去，再重新扫描（不用在目标机上装任何东西）\n"
    "  3) 机器上确实没有 RAID/HBA 卡（虚拟机常见）：这种情况**不需要传工具**，\n"
    "     见「主机」页「发现结果」列的那句话\n"
    "  4) 没实现：V1.0 的 NIC / IB 只能发现、不能匹配（附录 N1），RAID/HBA 才受支持"
)

#: 归到"压根没连上"的错误码。这一类的下一步是修网络/账号，
#: 与"连上了但没工具"（下一步是传送工具）必须能一眼分开。
#: 判定复用 Core 的 ``CONNECT_ERROR_CODES``（见文件顶部的别名导入）——
#: 「不可达」只由连接 / 认证类错误码决定，与"连上了但没认出设备"是两回事。
#: 「发现结果」列里的一句话结论（顺序即优先级）。
_FAIL_REASON_TOOL_MISSING = "目标机没有厂商工具 —— 先做一次「固件及工具传送」"
_FAIL_REASON_PARTIAL_TOOL = "部分厂商工具缺失 —— 见日志里的 Adapter 报错"
_FAIL_REASON_NO_DEVICE = "已连接，但没认出任何设备"
_FAIL_REASON_UNREACHABLE = "连不上 —— 见日志与清单里的地址/账号"
#: SSH 通、但这台机器上**连一个受支持的设备都没有**（虚机 / 未插卡）。
#: 必须与"缺工具"分开：后者下一步是传送工具，前者传了也没用。
#: 只有当**所有**可支持产品类型（RAID/HBA/NIC/IB/SWITCH）都没探到时才给这个结论。
_FAIL_REASON_NO_HARDWARE = (
    "SSH 正常，但机器上没有任何受支持的设备（RAID/HBA/NIC/IB 等）—— 无需传工具"
)
#: 机器上**有卡**，只是不属于本次所选的产品类型（第 2 步选了别的型号 / 只扫某类）。
#: 与"真没卡"的下一步完全不同：这里该改选或清空产品型号后重扫，而非断定没有设备。
_FAIL_REASON_TYPE_MISMATCH = (
    "SSH 正常，机器上有卡，但不属于本次所选产品类型 —— 请改选或清空「产品型号」后重扫"
)


def _scan_failure_verdict(item: dict) -> tuple[str, str]:
    """把一条扫描失败明细转成 ``(SSH 状态, 发现结果)`` 两个单元格文本。

    **为什么要拆成两列**：以前只有一列，内容写成
    ``可达（主机 srv-002 全部 Adapter 发现失败：BroadcomRAIDAdapter: 厂商工具 storcli64
    不可用…）`` —— 同一格里既说"连上了"又说"什么都没发现"，用户既不知道该修网络
    还是该传工具，长文本还会把整列撑爆。现在：SSH 状态只回答"连没连上"，
    发现结果只回答"连上之后认出了什么"。
    """
    code = str(item.get("error_code") or "")
    codes = [str(value or "") for value in (item.get("adapter_error_codes") or ())]
    if code in _CONNECT_ERROR_CODES:
        return "不可达", _FAIL_REASON_UNREACHABLE
    diagnosis = str(item.get("diagnosis") or "")
    if diagnosis == "no_supported_hardware":
        return "可达", _FAIL_REASON_NO_HARDWARE
    if diagnosis == "type_mismatch":
        return "可达", _FAIL_REASON_TYPE_MISMATCH
    if codes and all(value == "TOOL_MISSING" for value in codes):
        return "可达", _FAIL_REASON_TOOL_MISSING
    if "TOOL_MISSING" in codes:
        return "可达", _FAIL_REASON_PARTIAL_TOOL
    return "可达", _FAIL_REASON_NO_DEVICE


def _scan_failure_tooltip(item: dict) -> str:
    """失败明细的完整文本（挂 tooltip 与日志，不占表格列宽）。"""
    lines = [str(item.get("message") or "")]
    lines.extend(str(detail) for detail in item.get("adapter_errors") or ())
    unsupported = item.get("unsupported") or []
    if unsupported:
        lines.append(f"未实现 Adapter 的设备类型：{'、'.join(str(v) for v in unsupported)}")
    return "\n".join(line for line in lines if line)


# ---------------------------------------------------------------------- #
# 日志脱敏：把自由文本里的真实厂商名按配置表 display_vendor 洗掉
# ---------------------------------------------------------------------- #
# 实现已归位到 Core 的 :mod:`firmware_manager.product_scope`（GUI 与 CLI 共用一份口径），
# 本模块在文件头以 ``_build_vendor_log_mask`` / ``_mask_vendor_names`` / ``VendorLogMask``
# 别名再导出，供 ``gui.main`` 继续取用。见 ``product_scope.build_vendor_log_mask``。


def _device_row_matches(row: dict, query: str) -> bool:
    """设备行是否命中过滤词（**子串**匹配，不区分大小写）。

    匹配的字段刻意选全：现场找一张卡时，用户手里可能只有 BDF（机架上抄的）、
    只有型号（厂商给的清单）、或者只有主机名 / IP —— 少一个字段就等于逼他换一种找法。
    """
    haystack = " ".join(
        str(row.get(key) or "")
        for key in (
            "host_id",
            "host_address",
            "device_id",
            "pci_address",
            "controller_alias",
            "device_type",
            "vendor",
            "model",
            "firmware_version",
            "current_version",
            "target_version",
            "action",
            "risk_level",
            #             "rollback_path",
            "reason",
            "product_label",
            # 表格里「厂商 / 型号」显示的是产品表口径的名字（见 gui.main._filter_devices），
            # 过滤时若只看设备自报的 ``model``，用户按屏上看到的型号搜反而搜不到。
            "matched_label",
        )
    ).lower()
    return all(token in haystack for token in query.split())


def _format_kinds(kinds: dict[str, int]) -> str:
    """``{"RAID": 2, "NIC": 1}`` → ``"RAID×2, NIC×1"``（没有则 ``—``）。"""
    if not kinds:
        return "—"
    return "，".join(f"{name}×{count}" for name, count in sorted(kinds.items()))


def _cell_or_dash(value: object, *, fallback: str = "—") -> str:
    """空值统一渲染成 ``—``：满屏空格会让人以为"工具坏了"。"""
    text = str(value or "").strip()
    return text or fallback


#: 从文件名里猜版本号（至少两段数字，如 ``2.10.0.6``）。只取第一处命中。
_VERSION_IN_NAME = re.compile(r"\d+(?:\.\d+)+")


def _estimate_text(seconds: object, *, planned: bool) -> str:
    """设备表的「预估耗时」单元格文本。

    扫描行也显示估算 —— 用户正是靠它判断"这一批要刷多久"，等到生成计划才给数字
    就太晚了（那时已经在按这个数排队了）。取不到值时给出**原因**而不是空白：
    空白在表格里和"取值失败"长得一模一样。
    """
    from firmware_manager.estimates import format_duration

    try:
        value = int(seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—" if planned else _PENDING_PLAN
    if value <= 0:
        return "—" if planned else _PENDING_PLAN
    return format_duration(value)


def _tooltip_follows_text(widget) -> None:
    """让 tooltip 始终等于控件的当前文本。

    路径、厂商型号、版本号都可能比输入框宽，界面上显示成
    ``C:/Users/Gerry/Project/upgr…``。用户不该为了看全文去拉窗口 ——
    悬浮一下就能看到完整内容，这也是"显示不全时必须能看全"的兜底。
    """

    def _sync(*_args) -> None:
        for name in ("currentText", "text"):
            getter = getattr(widget, name, None)
            if callable(getter):
                text = str(getter()).strip()
                if text:
                    widget.setToolTip(text)
                return

    for signal_name in ("textChanged", "currentTextChanged"):
        signal = getattr(widget, signal_name, None)
        if signal is not None:
            signal.connect(_sync)
            break
    _sync()


def _guess_version(filename: str) -> str:
    """从固件文件名猜版本号，作为「导入固件镜像」表单的**预填值**。

    厂商镜像的命名五花八门（``Image_2.10.0.6_RAID-Linkdata_3260-10i.bin``、
    ``9560-16i-7.20.bin``），但版本号几乎总是"至少两段数字"。猜不出来就返回空串，
    让用户自己填 —— 猜错一个版本号会被写进 manifest 并在刷写前校验阶段才炸。
    """
    match = _VERSION_IN_NAME.search(Path(filename).stem)
    return match.group(0) if match else ""



def _load_history_events(w, job_id: str, hosts: dict[str, str]) -> None:
    """把历史 Job 的事件流读回内存（日志页选中一行时的回显数据面，``w`` = 主窗口）。

    只读事件表、**不写任何东西**，且整体失败静默降级（历史回看不该因读库失败
    而中断）—— 最坏情况退回"只有日志文本、没有命令回显"。

    ``hosts`` 参数保留（历史调用面签名不变），当前口径直接用事件行上的主机字段。
    """
    if w._ctx is None:
        return
    # 驱动任务（DRV-*）目录没有 job.log / host.log：扁平 ``*.log`` + result.json 走这里读。
    from .driver_history import merge_driver_job_logs

    merge_driver_job_logs(w, w._ctx.layout.job_dir(job_id))
    try:
        from firmware_manager.database.orm import TaskEventRow

        # **要哪列选哪列 + 在库层过滤命令行**：事件全量的大头是 stdout/stderr 两个
        # TEXT 列，且多数事件（状态跃迁）根本没有命令。整行 ORM 载入再在 Python 里
        # 丢弃，大 Job 回看一次会把几万行文本全塞进内存 —— 结果与展示口径等价，
        # 代价差一个量级。
        with w._ctx.db.session() as session:
            rows = (
                session.query(
                    TaskEventRow.task_id,
                    TaskEventRow.stage,
                    TaskEventRow.host_id,
                    TaskEventRow.device_id,
                    TaskEventRow.command,
                    TaskEventRow.return_code,
                    TaskEventRow.stdout,
                )
                .filter(
                    TaskEventRow.job_id == job_id,
                    TaskEventRow.command.isnot(None),
                    TaskEventRow.command != "",
                )
                .order_by(TaskEventRow.task_id, TaskEventRow.seq)
                .all()
            )
    except Exception:  # 历史回看是只读增强，失败保持现状
        return
    w._exec_records = {}
    w._log_command_lines = {}
    for task_id, stage, host_id, device_id, command, return_code, stdout in rows:
        label = _STAGE_EVENT_LABEL.get(str(stage or ""), str(stage or ""))
        command = str(command)
        w._exec_records.setdefault(task_id, []).append(
            {
                "stage": str(stage or ""),
                "stage_label": label,
                "host_id": host_id,
                "device_id": device_id,
                "task_id": task_id,
                "command": command,
                "return_code": return_code,
                "timed_out": False,
                "output": stdout,
            }
        )
        w._log_command_lines[f"{label} · $ {command}"] = task_id
