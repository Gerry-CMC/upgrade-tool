"""固件「生效方式」的**展示口径单一来源**（不参与执行决策）。

``Activation`` 是 Manifest 的声明（``hot_apply`` / ``reboot_required`` /
``power_cycle_required``）。执行期"要不要重启"的唯一口径仍是操作员在界面第 2 步的
选择（``Task.reboot_required``，见 :mod:`~firmware_manager.core.planner.reboot_policy`），
本模块**不碰它**。它只回答动手**之前**就该让人看见的那个问题：

    这张卡刷完要不要重启？普通重启够不够？

现场问题（2026-10-13）：声明 ``power_cycle_required`` 的卡**普通重启不生效**，
而生效方式在界面上**完全不可见**（``gui/`` 零引用）—— 操作员在第 2 步选完
「机器是否重启」就开刷，刷完版本没变才发现还得断电冷启动。这一步本可以在
刷之前就告诉他。

**五处共用本模块**：入库表单的「生效方式」选项（写入侧）、界面第 2 步（刷前）、
CLI ``plan`` 摘要（刷前）、升级后校验的归因提示（刷后）、报告处置建议（刷后）。
各写一份文案必然漂移 —— 本项目在"待人工处置口径"上已经吃过这个亏
（见 ``core/state/progress.needs_manual_intervention``）。

**本模块只做纯展示**：不建连、不读盘、不下发任何命令。
"""

from __future__ import annotations

from typing import Final

from ..constants import (
    DEFAULT_AC_POWER_OFF_TIMEOUT_SECONDS,
    DEFAULT_REBOOT_TIMEOUT_SECONDS,
    Activation,
)

__all__ = [
    "ACTIVATION_LABELS",
    "ACTIVATION_SHORT_LABELS",
    "HOST_IPMITOOL_PROBE",
    "HOST_POWER_CYCLE_COMMAND",
    "POWER_CYCLE_COMMAND",
    "UPLOAD_ACTIVATION_CHOICES",
    "ac_power_off_notice",
    "activation_declaration",
    "activation_label",
    "activation_notice",
    "choice_index",
    "choice_label",
    "declared_choice",
    "needs_ac_power_cycle",
    "needs_cold_boot",
    "needs_power_cycle",
    "power_cycle_command",
    "power_cycle_notice",
]

#: 断电冷启动命令（平台**由主控机带外下发**）。
#:
#: power cycle = 断电 + 上电。它与热重启（shutdown -r）的区别正是 PCIe 槽位有没有
#: 真正掉电 —— 声明 power_cycle_required 的卡只在掉电后才重载固件，所以对这类卡
#: 热重启**一定**白做（用户 2026-10-13 的口径）。
#:
#: 下发方式（2026-10-14 修订）：平台由主控机带外下发这条命令（唯一实现见
#: firmware_manager/core/oob_power.py），被控机本地 KCS（HOST_POWER_CYCLE_COMMAND）
#: 退为兜底。决策 D3 的边界随之下调为：带外**写**只允许 chassis power cycle 这一条；
#: chassis power status 仍是唯一允许的只读命令（白名单在 transport/liveness.py）。
#:
#: 2026-10-16 补充：主控侧默认传输改为纯 Python 的 **pyghmi**（现场主控是 Windows，
#: 没有 ipmitool 官方构建），这条 ipmitool 形式退为**兜底**传输，同时仍是给现场手动
#: 执行的等价命令 —— 两条传输发的是同一条 IPMI 命令（netfn 0x00 / cmd 0x02 / data 0x02）。
#:
#: 口令走 -f <口令文件> 而不是 -P <口令>：-P 的明文口令会进 argv，
#: 同机任何用户 ps aux / 任务管理器都能读到（与 transport/liveness.py 同一口径）；
#: pyghmi 传输连临时文件都不用，口令只在进程内存里。
POWER_CYCLE_COMMAND: Final[str] = (
    "ipmitool -I lanplus -H <BMC地址> -U <BMC用户名> -f <BMC口令文件> chassis power cycle"
)

#: 平台在**被控机上**下发的断电冷启动命令（B-1 口径，2026-10-14 起为**兜底**）。
#:
#: 与上面的 POWER_CYCLE_COMMAND 的分工：带外（主控）优先；带外不可用（没配 BMC /
#: 主控没装 ipmitool / BMC 不可达）时才由被控机自己走本地 KCS 接口（/dev/ipmi0）。
#: 这条**不带** -H/-U/-f —— 不需要 BMC 地址，也不需要把 BMC 口令铺到每台被控机
#: （§19.1 凭据零泄漏）。
#:
#: 只在"固件声明 power_cycle_required、操作员也选了重启"时替换 shutdown -r
#: （计划期的 power_cycle_after_upgrade，见 core/planner/reboot_policy.py）；
#: 两条通道都不成时**如实报错**（TOOL_MISSING），不静默退回热重启 ——
#: 热重启对这类卡一定白做，静默退回只会让现场以为激活过了。
HOST_POWER_CYCLE_COMMAND: Final[str] = "ipmitool chassis power cycle"

#: 断电前**唯一**能问清"这台机器有没有 ipmitool"的机会（只读；命令缺失与机器正在
#: 掉电在返回值上分不开，见 ``TaskRunner._issue_power_cycle``）。
HOST_IPMITOOL_PROBE: Final[str] = "command -v ipmitool"

#: 生效方式 → 中文标签（界面表格 / 计划摘要共用）。
ACTIVATION_LABELS: Final[dict[Activation, str]] = {
    Activation.HOT_APPLY: "刷完即生效（无需重启）",
    Activation.REBOOT_REQUIRED: "需重启主机后生效",
    Activation.POWER_CYCLE_REQUIRED: "需断电冷启动后生效（普通重启不生效）",
    Activation.AC_POWER_CYCLE_REQUIRED: "需 AC 完全掉电后生效（工具不下发重启，须现场拔电）",
}

#: 生效方式 → **短**标签（界面第 2 步「生效方式」格专用）。
#: 同升时这一格要并排放下两个组件各自的生效方式，长标签（带括号补充语）
#: 会把单元格撑爆；括号里的话移进 tooltip（见 ``gui/refresh._activation_item``）。
#: 与 :data:~ACTIVATION_LABELS 同放本模块：展示文案禁止各写各的（模块开头口径）。
ACTIVATION_SHORT_LABELS: Final[dict[Activation, str]] = {
    Activation.HOT_APPLY: "刷完即生效",
    Activation.REBOOT_REQUIRED: "需重启后生效",
    Activation.POWER_CYCLE_REQUIRED: "断电冷启动",
    Activation.AC_POWER_CYCLE_REQUIRED: "AC完全掉电",
}


#: 入库表单「生效方式」的四个可选项（用户 2026-10-13 口径：**默认留空**；
#: 2026-10-23 追加「AC 完全掉电」，**追加在末尾**以保持既有选项下标不变）。
#:
#: 为什么"留空"就是"刷完即生效"、而不是加一个显式的"刷完即生效"选项：库内既有
#: manifest 一个都没写 ``activation``，留空 = 不写这个字段 = 与既有包同形；
#: 而且"热生效"是**不需要任何额外动作**的那一种，猜错的代价最小（多刷一次/多停一次机
#: 都比"以为要重启、其实不用"贵）。
UPLOAD_ACTIVATION_CHOICES: Final[tuple[tuple[str, Activation | None], ...]] = (
    ("（不选 = 刷写完即生效）", None),
    ("刷写后需要重启才生效（普通重启即可）", Activation.REBOOT_REQUIRED),
    ("刷写后需要掉电重启才生效（普通重启不生效）", Activation.POWER_CYCLE_REQUIRED),
    (
        "刷写后需要 AC 完全掉电才生效（工具不下发重启，须现场拔电）",
        Activation.AC_POWER_CYCLE_REQUIRED,
    ),
)


def _as_activation(value: object) -> Activation | None:
    """把界面 / 持久化层传来的选项值归一成 Activation | None。

    **为什么不直接比对象身份**：Activation 是 str 子类，Qt 的
    QComboBox.addItem(label, choice) 会在 QVariant 里把它降级成**普通 str**
    （2026-10-14 实测：currentData() 拿回 "power_cycle_required"，而所有 is 比较
    全部落空）。YAML / JSON 往返同样只会给字符串。于是用户在入库表单里选
    「掉电冷启动」，activation_declaration 却走了"留空"那一支，manifest 被写成
    "刷完即生效" —— 现场刷完版本没变才发现。

    归一化放在本模块（选项 → 字段映射的唯一归属），不让两个入库对话框各自记得先
    Activation(...)；也顺手让"读了 YAML 直接喂进来"的调用方不用先转类型。
    """
    if value is None or isinstance(value, Activation):
        return value
    if isinstance(value, str):
        try:
            return Activation(value)
        except ValueError:
            # 认不出的取值按"未声明"处理：本模块只做展示/映射，不替用户猜一个模式。
            return None
    return None


def activation_declaration(choice: Activation | None) -> tuple[bool, Activation | None]:
    """入库表单的选项 → Manifest 的 ``(reboot_required, activation)`` 两个字段。

    * 留空 / 热生效 → ``(False, None)``：两个字段都不写；
    * ``reboot_required`` → ``(True, None)``：沿用**既有写法**（``activation`` 仍留空，
      由 :attr:~firmware_manager.core.models.manifest.FirmwareManifest.effective_activation
      按 ``reboot_required`` 推导）—— 这样"重启就够了"这类包的 manifest 形状与
      2026-10-12 之前完全一致，不会因为过了一次界面就改头换面；
    * ``power_cycle_required`` → ``(True, POWER_CYCLE_REQUIRED)``：这是 ``activation``
     唯一必须显式落盘的取值 —— ``reboot_required`` 表达不了"必须断电"这一层。
    """
    choice = _as_activation(choice)
    if choice is Activation.AC_POWER_CYCLE_REQUIRED:
        return True, Activation.AC_POWER_CYCLE_REQUIRED
    if choice is Activation.POWER_CYCLE_REQUIRED:
        return True, Activation.POWER_CYCLE_REQUIRED
    if choice is Activation.REBOOT_REQUIRED:
        return True, None
    return False, None


def declared_choice(reboot_required: bool, activation: Activation | None) -> Activation | None:
    """:func:~firmware_manager.core.models.manifest.FirmwareManifest 的两个字段 → 表单该预选的选项。

    **两项都要看**：只看 ``activation`` 会把库内既有包（一个都没写它）全预填成"留空"，
    于是"修改已有固件"保存一次就把"需重启"静默改成"刷完即生效"；只看
    ``reboot_required`` 则分不清 ``power_cycle_required``（它的两项都是 True）。
    ``activation`` 优先。
    """
    activation = _as_activation(activation)
    if activation is Activation.AC_POWER_CYCLE_REQUIRED:
        return Activation.AC_POWER_CYCLE_REQUIRED
    if activation is Activation.POWER_CYCLE_REQUIRED:
        return Activation.POWER_CYCLE_REQUIRED
    if activation is Activation.REBOOT_REQUIRED or reboot_required:
        return Activation.REBOOT_REQUIRED
    return None


def choice_index(choice: Activation | None) -> int:
    """选项在 :data:~UPLOAD_ACTIVATION_CHOICES 里的下标；找不到回 ``0``（= 留空）。

    界面预填用它而不是 ``QComboBox.findData``：Qt 对 ``None`` 的 ``userData`` 是
    空 ``QVariant``，``findData(None)`` 的命中与否依赖绑定层版本，赌不起。
    """
    choice = _as_activation(choice)
    for index, (_label, value) in enumerate(UPLOAD_ACTIVATION_CHOICES):
        if value is choice:
            return index
    return 0


def choice_label(choice: Activation | None) -> str:
    """入库表单那一行摘要用的**短**标签（长选项文案放不下）。"""
    choice = _as_activation(choice)
    if choice is Activation.AC_POWER_CYCLE_REQUIRED:
        return "需AC完全掉电才生效"
    if choice is Activation.POWER_CYCLE_REQUIRED:
        return "需掉电重启才生效"
    if choice is Activation.REBOOT_REQUIRED:
        return "需重启才生效"
    return "刷完即生效（未声明）"


def activation_label(activation: Activation | None) -> str:
    """生效方式的中文标签；``None`` 给 ``-``、未登记原样回英文。

    **漏译就显英文**：静默变成空串会让人以为"这一列没有内容"，而中文界面里
    冒出一个英文枚举值一眼就能被发现（与 ``reporter._zh_category`` 同一口径）。
    """
    if activation is None:
        return "-"
    return ACTIVATION_LABELS.get(activation, str(getattr(activation, "value", activation)))


def activation_short_label(activation: Activation | None) -> str:
    """生效方式的**短**标签（表格单元格用）；``None`` 给 ``-``、未登记原样回英文。

    与 :func:~activation_label 同一退化口径（漏译显英文而不是空串），只是措辞更短；
    完整说明走 tooltip，不由这一句承担。
    """
    if activation is None:
        return "-"
    return ACTIVATION_SHORT_LABELS.get(activation, str(getattr(activation, "value", activation)))


def needs_power_cycle(activation: Activation | None) -> bool:
    """该生效方式是否**由平台自动下发**断电冷启动（``chassis power cycle``）。

    **不含 AC 完全掉电**：那一种平台不下发任何命令（见 :func:`needs_ac_power_cycle`）。
    把两者混在这里，计划期就会给 AC 条目盖 ``power_cycle_after_upgrade``，
    从而触发冷启动通道预检并真的发出一条 power cycle —— 与用户口径相反。
    """
    return activation is Activation.POWER_CYCLE_REQUIRED


def needs_ac_power_cycle(activation: Activation | None) -> bool:
    """该生效方式是否需要**AC 完全掉电**（平台不下发任何命令，只等现场拔电）。"""
    return activation is Activation.AC_POWER_CYCLE_REQUIRED


def needs_cold_boot(activation: Activation | None) -> bool:
    """该生效方式是否**普通重启不够**（断电冷启动**或** AC 完全掉电）。

    界面「生效方式」列标红 / 排严用的就是它：两者对操作员的后果一样（选「是」都得多
    做一步），区别只在**那一步由谁做**（平台带外下发 vs 现场拔电）。
    """
    return needs_power_cycle(activation) or needs_ac_power_cycle(activation)


def power_cycle_command(
    *,
    bmc_address: str | None = None,
    username: str | None = None,
    password_file: str | None = None,
) -> str:
    """断电冷启动命令：**三项实参齐**才给具体命令，否则给占位模板。

    刻意不做"部分替换"：只有 BMC 地址却不知口令文件时，拼出的命令看着能敲、
    一敲就错，比一个明确的占位符更坑人（现场会以为工具给的命令本身就是错的）。
    """
    if not (bmc_address and username and password_file):
        return POWER_CYCLE_COMMAND
    return (
        f"ipmitool -I lanplus -H {bmc_address} -U {username} -f {password_file} chassis power cycle"
    )


def power_cycle_notice() -> str:
    """``power_cycle_required`` 的**刷前**提示（界面第 2 步 / 计划摘要）。"""
    return (
        "本型号固件只有「断电冷启动」才会重载：普通重启（shutdown -r）不生效。"
        "第 2 步选了「重启」时，平台会**由主控机带外**下发一次 chassis power cycle"
        "（默认走 pyghmi，主控机不需要装 ipmitool；等价的 ipmitool 命令是 "
        f"{POWER_CYCLE_COMMAND}）；"
        "若带外不可达（BMC 连不上 / 主控既没有 pyghmi 也没有 ipmitool），"
        "自动回退到被控机本地执行 "
        f"{HOST_POWER_CYCLE_COMMAND}。"
        "两条通道都不成时会如实报错，那时请在 BMC 上手动执行上面那条带外命令。"
    )


def _budget_text(seconds: int) -> str:
    """等待预算的人话：``3600`` → ``"3600 秒（60 分钟）"``。

    秒数照抄、不做圆整：现场要拿它跟 ``settings.yaml`` 里的数字对账。
    """
    total = max(int(seconds), 0)
    if total and total % 60 == 0:
        return f"{total} 秒（{total // 60} 分钟）"
    return f"{total} 秒"


def ac_power_off_notice(
    *,
    ac_power_off_timeout: int | None = None,
    reboot_timeout: int | None = None,
) -> str:
    """``ac_power_cycle_required`` 的**刷前**提示（界面第 2 步 / 计划摘要）。

    与 :func:`power_cycle_notice` 的关键差别必须说清：这一种**平台不下发任何命令**。
    否则现场会以为"和断电冷启动一样、工具会自己发"，坐在工位等 —— 预算耗光被判
    ``HOST_UNREACHABLE``，而机器从头到尾没掉过电。

    **两段预算必须分别报数**（2026-10-27）：等拔电是人的动作（默认 60 分钟），确认离线后
    的回环是机器的事（默认 15 分钟）。只报一个数会让现场以为"超过它就算失败"，
    也会在调大拔电预算时误以为回环等待跟着放宽了。

    ``ac_power_off_timeout`` / ``reboot_timeout`` 不传则按 ``constants`` 的默认值展示；
    调用方手上有 Settings 时应传入**实际配置值**。
    """
    off_budget = _budget_text(
        DEFAULT_AC_POWER_OFF_TIMEOUT_SECONDS
        if ac_power_off_timeout is None
        else ac_power_off_timeout
    )
    loop_budget = _budget_text(
        DEFAULT_REBOOT_TIMEOUT_SECONDS if reboot_timeout is None else reboot_timeout
    )
    return (
        "本型号固件只有对主机执行「AC 完全掉电」才会重载：拔掉/切断**全部** AC 电源输入，"
        "机内（含 BMC 待机供电）彻底失电后再上电。普通重启（shutdown -r）与带外 "
        "chassis power cycle 都不够。"
        "第 2 步选了「重启」时，平台**不会下发任何重启/冷启动命令** —— "
        f"只提示现场拔电，并在 timeout.ac_power_off_timeout（默认 {off_budget}）内等待主机先离线；"
        f"一旦观测到离线（= 已确定拔电），等回环上电改按 timeout.reboot_timeout"
        f"（默认 {loop_budget}）**重新起算满额**，逻辑与自动重启一致。"
        "请确保升级窗口内可以到现场操作；若无法到场，请改选「不重启」并另行安排。"
    )


def activation_notice(
    activation: Activation | None,
    *,
    ac_power_off_timeout: int | None = None,
    reboot_timeout: int | None = None,
) -> str | None:
    """非热生效产品的刷前提示；热生效 / 未声明返回 ``None``（不占版面）。"""
    if needs_ac_power_cycle(activation):
        return ac_power_off_notice(
            ac_power_off_timeout=ac_power_off_timeout,
            reboot_timeout=reboot_timeout,
        )
    if needs_power_cycle(activation):
        return power_cycle_notice()
    if activation is Activation.REBOOT_REQUIRED:
        return "本型号固件需主机重启后才生效（普通重启即可）。"
    return None
