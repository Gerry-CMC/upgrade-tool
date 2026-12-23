"""全平台统一契约常量（枚举 / Literal / 错误码字典 / 不变量）。

PRD 依据：§2.3（动作）、§11.2（PlanAction）、§11.4（RiskLevel）、§13.1（JobStatus）、
§13.2（Task 结果）、§13.3（最终状态互斥守恒）、§14（状态机与 FLASH_BOUNDARY）、
§16.1（锁）、§17.1（硬/软阻断）、§19.3（错误码字典）、§20（报告分类）。

硬性约束落点（本文件是这些约束的"数据化"位置，改代码前先改这里）：
  * 约束 6：错误一律取 :data:`ErrorCode`，禁止自由文本错误字符串。
  * 约束 7：硬阻断永不可被 ``--force`` 覆盖，见 :data:`FORCEABLE_ERROR_CODES`。
  * 约束 5：仅越过 FLASH_BOUNDARY 后的失败可进回滚，见 :data:`POST_FLASH_STATES`。
  * 约束 11：:data:`FINAL_STATE_REPORT_CATEGORY` 保证最终状态互斥且报告计数守恒。
"""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Final, Literal

#: ``is_boot_device`` 三态。归属 constants 以避免 constants ← models 循环导入。
BootDeviceState = Literal["yes", "no", "unknown"]

# ======================================================================
# 1. Literal 字面量类型（对外可序列化的闭合集，用于 YAML / JSON 边界）
# ======================================================================

DeviceTypeLiteral = Literal["raid", "hba", "nic", "ib", "switch"]
ControllerModeLiteral = Literal["RAID", "IT", "HBA", "UNKNOWN"]
BootBlockPolicyLiteral = Literal["ignore", "warn", "fail"]
SlotKeyLiteral = Literal["pci_address", "serial", "controller_index"]
OutputFormatLiteral = Literal["text", "json"]
ReportFormatLiteral = Literal["json", "csv", "html"]
Hex64Literal = str  # 由 pydantic Pattern 约束为 64 位十六进制（§10.2）

# ======================================================================
# 2. 枚举（进程内一律使用枚举，禁止裸字符串）
# ======================================================================


class _StrEnum(str, Enum):
    """``str`` 兼容枚举：既可在 pydantic 中做闭集校验，也可直接写入 YAML/JSON/SQLite。"""

    def __str__(self) -> str:  # pragma: no cover - 展示辅助
        return self.value


class DeviceType(_StrEnum):
    RAID = "raid"
    HBA = "hba"
    NIC = "nic"
    IB = "ib"
    #: PCIe Switch（如 Stars C82 PSW 系列）—— ps3cli 的 ``/psw{c_index}``
    #: 子命令族（``download file=… fwtype=4``）。
    #: 它不参与 ``lspci`` 的 class code 自动发现（PCIe 桥类 0604 在每台机器上都是
    #: 几十个根端口/上游桥，映射成 switch 会把主板芯片组全扫成设备），只能靠
    #: ``products.yaml`` 的 ``pci_ids`` 精确命中。
    #:
    #: **规范值必须是小写无空格的 ``switch``**：全链路（ProductModel 校验、
    #: ``type_enum``、``(tool, device_type)`` Adapter 解析、发现顺序）都对 device_type
    #: 做 ``strip().lower()`` 后比对，带大写/空格的值永远匹配不上。产品表里想写
    #: 厂家叫法 ``PCIe Switch`` 由 :mod:`firmware_manager.catalog` 的别名表在加载时归一，
    #: 展示名再由 ``device_type_display`` 还原成 ``PCIe Switch``。
    SWITCH = "switch"


class ControllerMode(_StrEnum):
    """§8 / §2.2：同型号 RAID 与 IT(HBA) 模式固件包不通用，必须参与匹配。"""

    RAID = "RAID"
    IT = "IT"
    HBA = "HBA"
    UNKNOWN = "UNKNOWN"


class HealthStatus(_StrEnum):
    """§8 ``health``：存储类须含阵列状态，degraded / rebuilding 触发软阻断（§17.1）。"""

    OPTIMAL = "OPTIMAL"
    DEGRADED = "DEGRADED"
    REBUILDING = "REBUILDING"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


#: 阵列非 Optimal —— 默认 BLOCKED，需显式 ``--force --reason`` 覆盖（§17.1 设备健康门槛）。
UNHEALTHY_ARRAY_STATES: Final[Set[HealthStatus]] = frozenset(
    {HealthStatus.DEGRADED, HealthStatus.REBUILDING, HealthStatus.FAILED, HealthStatus.UNKNOWN}
)


class AdapterStatus(_StrEnum):
    """§9 Adapter 统一返回状态（约束 6：Adapter 只返回 AdapterResult，不抛裸异常）。"""

    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    NOT_SUPPORTED = "NOT_SUPPORTED"


class PlanAction(_StrEnum):
    """§2.3 / §11.1 计划动作（五态；BLOCK 仅作用于升级规划路径，不约束回滚链路）。

    ``SKIP`` 现在只可能来自**人工编辑的计划文件**（GUI「设备」页把某张卡改成跳过）——
    自 V1.14 起 Planner 不再按版本高低自动判 SKIP：同版本 / 降级重刷都照刷。
    """

    UPGRADE = "UPGRADE"
    SKIP = "SKIP"
    BLOCK = "BLOCK"
    NO_MATCH = "NO_MATCH"
    UNSUPPORTED = "UNSUPPORTED"


class RiskLevel(_StrEnum):
    """§11.4 计算输入 → 消费行为。"""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Activation(_StrEnum):
    """固件「生效方式」—— Manifest 声明（``activation``），**不是重启决策依据**。

    执行期"要不要重启"的唯一口径仍是操作员在第 2 步的选择（``Task.reboot_required``，
    见 :mod:`~firmware_manager.core.planner.reboot_policy`）。本枚举只回答另一个问题：
    **"刷完版本没变"是不是预期** —— 从而让升级后校验给得出正确的下一步
    （重启 / 断电冷启动 / 真失败），而不是一律丢一句"版本不匹配"。

    ``POWER_CYCLE_REQUIRED`` 单独存在是 2026-10-12 的现场口径：有些卡只有**断电冷启动**
    才会重载固件，普通 ``reboot``（热重启）不生效。不把它与 ``REBOOT_REQUIRED`` 分开，
    现场会在软重启后反复看到校验不过，且无从判断该不该继续断电。

    ``AC_POWER_CYCLE_REQUIRED``（2026-10-23）是再进一步的一档：现场只允许**人工拔电**，
    要求平台**不下发**任何重启/冷启动命令 —— 连 ``chassis power cycle`` 都不发。
    """

    HOT_APPLY = "hot_apply"
    """刷完即生效：刷完版本不符就是**真失败**，没有任何"等激活"的余地。"""
    REBOOT_REQUIRED = "reboot_required"
    """需主机重启后生效（``reboot`` 即可）。"""
    POWER_CYCLE_REQUIRED = "power_cycle_required"
    """需**断电冷启动**后生效 —— 普通重启不生效（现场须按带外/人工断电流程执行）。"""
    AC_POWER_CYCLE_REQUIRED = "ac_power_cycle_required"
    """需 **AC 完全掉电**后生效（2026-10-23 用户口径）—— 现场拔掉/切断全部 AC 输入、
    机内（含 BMC 待机供电）彻底失电后再上电才重载固件。

    与 :attr:`POWER_CYCLE_REQUIRED` 的**唯一区别在执行侧**：后者的执行语义是"平台
    自动下发一次带外 chassis power cycle（被控机 KCS 兜底）"，本方式**连那条命令都不发** ——
    平台只提示现场拔电，并按重启等待预算等主机先离线再回环。
    """


class RollbackClass(_StrEnum):
    """§10.3 Manifest 声明的回滚能力分类。"""

    A = "A"  # 自动回滚
    B = "B"  # 条件回滚（Adapter 运行时动态判断）
    C = "C"  # 不支持回滚


class RollbackPath(_StrEnum):
    """§10.3 回滚路径决策表（顺序即优先级；1→4 逐条退化）。"""

    BACKUP_BANK = (
        "BACKUP_BANK"  # 1 双镜像 bank 切换（须过 backup_bank_version == original_version）
    )
    REPO_IMAGE = "REPO_IMAGE"  # 2 仓库 rollback.firmware_file 重刷
    DUMPED_IMAGE = "DUMPED_IMAGE"  # 3 Backup 阶段转储并回收到主控的运行镜像
    NONE = "NONE"  # 4 判 ROLLBACK_NO_ARTIFACT → 等同类型 C


class Component(_StrEnum):
    """**升级组件**（2026-10-15 组件化升级）—— 一块卡上可独立刷写、独立校验版本的部分。

    现场诉求：同一张卡存在仅升 CPLD、仅升 Firmware 两种真实场景。原架构是
    "一台设备一份 Manifest、一个 target_version"，同一设备命中 ≥2 份 Manifest
    即判 :data:`ErrorCode.AMBIGUOUS_FIRMWARE_MATCH` 阻断 —— 直接给同卡再加一份
    CPLD 包，会把 Firmware 的匹配也一起打成歧义。故引入本维度：**匹配先按组件分区，
    歧义只在同一组件内判定**。

    ``FIRMWARE`` 是缺省值：既有 Manifest / 既有 plan.yaml 一个都不改，行为逐字不变
    （它们没写 ``component``，即 firmware）。
    """

    FIRMWARE = "firmware"
    """固件主体（FW Package / Firmware Version）。缺省组件。"""
    CPLD = "cpld"
    """板载 CPLD（CPLD Version）。镜像与命令都与固件主体不同，须分别声明。"""


#: 组件的中文展示名（GUI / 报告共用一份，禁止各写各的）。
COMPONENT_LABELS: Final[Mapping[Component, str]] = MappingProxyType(
    {
        Component.FIRMWARE: "固件",
        Component.CPLD: "CPLD",
    }
)


#: 「升级组件」选择的**范围**取值：两个组件同升（2026-10-16）。
#:
#: 刻意**不是** :class:`Component` 的成员 —— ``Component`` 描述"一个可独立刷写、
#: 独立校验版本的部分"，而它是"这次要刷哪几个"。两者层次不同，混进同一个枚举会让
#: "按组件分区匹配"之类的代码把 ``both`` 也当成一个组件去匹配。
PAIR_SELECTION: Final[str] = "both"


def components_of_selection(value: str) -> tuple[Component, ...]:
    """把界面的「升级组件」取值翻成**要刷的组件**（顺序与执行期同源）。

    ``"both"`` 的展开顺序恒为 :data:`core.models.plan.COMPONENT_ORDER`（CPLD → 固件）：
    现场口径是"先升 CPLD、再升固件，最后掉电重启"，而 CPLD 刷完**不复位**，
    顺序反过来会让固件先跑、CPLD 后跑，最后那一次掉电冷启动只激活固件。
    """
    if value == PAIR_SELECTION:
        from .core.models.plan import COMPONENT_ORDER

        return COMPONENT_ORDER
    return (Component(value),)


class ComponentOutcome(_StrEnum):
    """**逐组件**的执行结论（组件同升，2026-10-15）。

    它与 :class:`FinalState` 是两个层次：``FinalState`` 是 **Task 级**业务终态、
    也是 §20 计数守恒的计数单位；本枚举只回答「这一个组件刷成了没有」。

    ⚠ **绝不能**把它折进 :data:`FINAL_STATE_REPORT_CATEGORY`：那会破坏最终状态的
    一一对应，等于把 §20 守恒的结构保证拆掉。逐组件结论只做**报告明细**。
    """

    SUCCEEDED = "succeeded"
    """该组件已刷写且版本校验通过（或按声明的生效方式判定为「已刷、待激活」）。"""
    FAILED = "failed"
    """该组件已下发刷写命令，且失败（或刷完版本不符）。"""
    NOT_ATTEMPTED = "not_attempted"
    """该组件本轮**没有被刷写**：上传阶段即失败，或前一个组件已经失败。"""


class JobStatus(_StrEnum):
    """§13.1 Job 聚合态（由 Task 结果汇总派生，与 TaskFsmState 层级不同，不得混用）。"""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    ROLLBACK_IN_PROGRESS = "ROLLBACK_IN_PROGRESS"
    ROLLBACK_COMPLETED = "ROLLBACK_COMPLETED"
    ROLLBACK_FAILED = "ROLLBACK_FAILED"
    CANCELLED = "CANCELLED"


class UpgradeResult(_StrEnum):
    """§13.3 升级阶段结果。"""

    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    ABORTED = "ABORTED"
    BLOCKED = "BLOCKED"
    NO_MATCH = "NO_MATCH"
    UNSUPPORTED = "UNSUPPORTED"
    SKIPPED = "SKIPPED"
    STALE_PLAN = "STALE_PLAN"


class RollbackResult(_StrEnum):
    """§13.3 回滚阶段结果（``NOT_ATTEMPTED`` = 未进入回滚链路，含 flash 前失败）。"""

    N_A = "N/A"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    NOT_SUPPORTED = "NOT_SUPPORTED"
    NOT_ATTEMPTED = "NOT_ATTEMPTED"


class FinalState(_StrEnum):
    """§13.3 最终业务态：**互斥且必居其一**，全部计数之和 == Job 的 Task 总数（约束 11）。"""

    SUCCESS = "SUCCESS"
    ROLLBACK_SUCCESS = "ROLLBACK_SUCCESS"
    FAILED = "FAILED"
    ROLLBACK_FAILED = "ROLLBACK_FAILED"
    ABORTED = "ABORTED"
    BLOCKED = "BLOCKED"
    DEVICE_LOST = "DEVICE_LOST"
    HOST_UNREACHABLE = "HOST_UNREACHABLE"
    NO_MATCH = "NO_MATCH"
    UNSUPPORTED = "UNSUPPORTED"
    SKIPPED = "SKIPPED"
    STALE_PLAN = "STALE_PLAN"


class ReportCategory(_StrEnum):
    """§20 报告分类，与 :class:`FinalState` 一一对应（守恒由此保证）。

    **``value`` 是机器接口**（``summary.json`` 的 ``counts`` 键、``summary.csv``
    的 ``report_category`` 列），改动即破坏下游解析，任何情况下都不要翻译它。
    中文只加在 :data:`REPORT_CATEGORY_ZH` 里，供 ``summary.html`` 这类给人读的
    产物取用。
    """

    UPGRADE_SUCCESS = "Upgrade Success"
    ROLLBACK_SUCCESS = "Rollback Success"
    UPGRADE_FAILED = "Upgrade Failed"  # 已越过刷写边界的失败（设备需人工核对实际固件版本）
    ROLLBACK_FAILED = "Rollback Failed"  # 保留：回滚功能已停用，计数恒为 0
    ABORTED = "Aborted(pre-flash)"
    BLOCKED = "Blocked"
    DEVICE_LOST = "Device Lost"
    HOST_UNREACHABLE = "Host Unreachable"
    NO_MATCH = "No Match"
    UNSUPPORTED = "Unsupported"
    SKIPPED = "Skipped"
    STALE_PLAN = "Stale Plan"


class TaskFsmState(_StrEnum):
    """§14 Task 级生命周期状态（含回滚链路、失败出口、设备丢失与重启保护）。

    ``FLASH_BOUNDARY`` 是伪状态（分界标记）：它是"是否允许回滚"的唯一分界（约束 5）。
    """

    # 前段（设备未被写操作触碰）
    PENDING = "PENDING"
    CONNECTING = "CONNECTING"
    FAILED_CONNECT = "FAILED_CONNECT"
    DISCOVERING = "DISCOVERING"
    FAILED_DISCOVERY = "FAILED_DISCOVERY"
    MATCHING = "MATCHING"
    PLAN_GUARD = "PLAN_GUARD"
    PREFLIGHT = "PREFLIGHT"
    DEVICE_LOCK_ACQUIRE = "DEVICE_LOCK_ACQUIRE"
    BACKUP = "BACKUP"
    UPLOADING = "UPLOADING"
    UPLOAD_VERIFY = "UPLOAD_VERIFY"
    # 分界（伪状态）
    FLASH_BOUNDARY = "FLASH_BOUNDARY"
    # 后段（已下发 flash，允许进入回滚决策）
    UPGRADING = "UPGRADING"
    UPGRADE_FAILED = "UPGRADE_FAILED"
    REBOOT_DECISION = "REBOOT_DECISION"
    REBOOT_RISK_CONFIRM = "REBOOT_RISK_CONFIRM"
    AWAIT_MANUAL = "AWAIT_MANUAL"
    #: 非终态挂起点：本机 flash 已成功，但**等待同主机全部设备升完**才统一重启。
    #: 期间不是"失败"，也不是"完成" —— 进度显示不入 100%，状态显示「等待重启」。
    REBOOT_PENDING = "REBOOT_PENDING"
    REBOOTING = "REBOOTING"
    WAIT_REBOOT = "WAIT_REBOOT"
    RECONNECT = "RECONNECT"
    DEVICE_PRESENCE_PROBE = "DEVICE_PRESENCE_PROBE"
    DEVICE_LOST_PROBE = "DEVICE_LOST_PROBE"
    VERIFYING = "VERIFYING"
    # 回滚链路
    ROLLBACK_DECISION = "ROLLBACK_DECISION"
    ROLLBACK_PRECHECK = "ROLLBACK_PRECHECK"
    ROLLBACK_UPLOADING = "ROLLBACK_UPLOADING"
    ROLLBACK_EXECUTING = "ROLLBACK_EXECUTING"
    ROLLBACK_VERIFYING = "ROLLBACK_VERIFYING"
    # 终态
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"  # 越过 FLASH_BOUNDARY 后无法回滚 / 无固件（§14 ROLLBACK_DECISION 出口）
    ABORTED = "ABORTED"
    BLOCKED = "BLOCKED"
    NO_MATCH = "NO_MATCH"
    UNSUPPORTED = "UNSUPPORTED"
    STALE_PLAN = "STALE_PLAN"
    DEVICE_LOST = "DEVICE_LOST"
    HOST_UNREACHABLE = "HOST_UNREACHABLE"
    ROLLBACK_SUCCESS = "ROLLBACK_SUCCESS"
    ROLLBACK_FAILED = "ROLLBACK_FAILED"
    CANCELLED = "CANCELLED"  # 仅允许在 Task 边界生效（§13.1）


class TaskStage(_StrEnum):
    """§19.1 日志 ``stage`` 字段与日志文件名（discovery.log / preflight.log ...）。"""

    #: 建连与"执行通道就绪"（含产品表 flash 命令的自证 —— 那一步会探一次工具）。
    #:
    #: 为什么要单独立一个阶段：``_connect`` 里跑的远端命令过去被记成「状态」，
    #: 因为 :class:`TaskRunner` 的 ``_stage`` 默认值是 ``STATE``，而 ``_connect``
    #: 又不设置它。现场看到「状态 · test -x /tmp/fwmanager/dist/sas4ircu 退出码 1」
    #: 时，没人知道那条命令属于哪一步（V1.13 现场反馈）。
    CONNECT = "connect"
    DISCOVERY = "discovery"
    PREFLIGHT = "preflight"
    #: 设备锁的**获取与释放**（``/run/lock/fwmanager/<host_id>/<device_id>.lock``）。
    #:
    #: 为什么要单独立一个阶段：取锁与释放锁各要跑一两条 ``bash -c``（``mkdir`` +
    #: 写 ``owner.meta`` / ``rm -f`` + ``rmdir``），而这两个方法过去都不设置
    #: ``_stage`` —— 于是取锁被上一步的 ``PREFLIGHT`` 盖住（日志里成了
    #: 「预检 · sudo -n bash -c 'mkdir … owner.meta'」），释放锁被 ``VERIFY`` 盖住
    #: （成了「校验版本 · rm -f …/owner.meta」）。两条都不是那一步在做的事，
    #: 而"这条命令属于哪一步"恰恰是排障要先回答的问题（V1.13 现场反馈，
    #: 与 ``CONNECT`` / ``PRE_FLASH`` / ``PRESENCE`` 同一类问题、同一套修法）。
    #:
    #: 注意 ``PREFLIGHT`` 里那条读 ``owner.meta`` 的命令（``DeviceLockCheck``）
    #: 仍归「预检」—— 它是**预检项**，不是取锁。
    LOCK = "lock"
    BACKUP = "backup"
    UPLOAD = "upload"
    #: **写设备之前**的只读守卫（cIndex 下发前复校、远端哈希复校…）。
    #:
    #: 为什么单独立一个阶段、而不是并进 ``UPGRADE``：这些命令是**只读**的，却夹在
    #: 刷写步骤里执行（复校必须紧贴下发那一刻才有意义，不能前移到预检）。归到
    #: ``UPGRADE`` 会让日志出现「刷写固件 · ps3cli /call show all」这种行 ——
    #: 现场据此以为"刷写命令被写成了 show all"（真实现场反馈，JOB-20260924T090739）。
    #: 阶段名只说"在哪个步骤"，不区分"这条命令是不是真的在刷" —— 而这个区别
    #: 恰恰是排障时最要紧的一条，所以给它一个自己的名字。
    PRE_FLASH = "pre_flash"
    UPGRADE = "upgrade"
    ROLLBACK = "rollback"
    #: 刷写后的**设备存在性探测**（``lspci -nnD`` 看卡还在不在总线上，必要时 PCI rescan）。
    #:
    #: 为什么必须与 ``UPGRADE`` 分开：这一步是**只读**的，却紧跟在 flash 之后执行，
    #: 而 ``_presence_probe`` 过去不设置 ``_stage``，于是那条 ``lspci -nnD`` 被记成
    #: 「刷写固件」——现场据此以为"刷写命令里夹了一条 lspci"（V1.13 现场反馈）。
    #: 与 ``PRE_FLASH`` 同一类问题、同一套修法。
    PRESENCE = "presence"
    VERIFY = "verify"
    REBOOT = "reboot"
    STATE = "state"


class BlockingLevel(_StrEnum):
    """§17.1 / §19.3 阻断分级。"""

    HARD = "HARD"  # 永不可被 --force 覆盖
    HARD_NO_FORCE = "HARD_NO_FORCE"  # 硬阻断且明文禁止 force（LOCK_HELD）
    SOFT = "SOFT"  # 可显式覆盖，但必须 --reason 留痕
    WARNING = "WARNING"  # 仅告警
    INFORMATIONAL = "INFORMATIONAL"  # 非阻断（NO_MATCH / UNSUPPORTED 等）


#: 阻断级别由强到弱（越靠前越"拦得住"）。用于"同一检查项多次报错时取最严一条"，
#: 以及预检报告分组时的单调排序 —— **禁止**在业务代码里散落 ``if level == ...`` 比较。
#: ``WARNING`` 排在 ``SOFT`` 之后：软阻断默认 BLOCKED（需显式 --force），
#: 而 WARNING 只是提示，二者不可互换（§17.1）。
BLOCKING_LEVEL_RANK: Final[Mapping[BlockingLevel, int]] = MappingProxyType(
    {
        BlockingLevel.HARD: 0,
        BlockingLevel.HARD_NO_FORCE: 1,
        BlockingLevel.SOFT: 2,
        BlockingLevel.WARNING: 3,
        BlockingLevel.INFORMATIONAL: 4,
    }
)


class RollbackTrigger(_StrEnum):
    """§19.3 "触发回滚" 列。"""

    NO = "NO"  # 不触发
    YES = "YES"  # 进入 ROLLBACK_DECISION
    TRUTH_CHECK_FIRST = "TRUTH_CHECK_FIRST"  # 先做设备侧真相确认（超时类）
    MANUAL_AFTER_ATTEMPT = "MANUAL_AFTER_ATTEMPT"  # 尝试后转人工
    MANUAL_ONLY = "MANUAL_ONLY"  # 转人工
    IMPOSSIBLE = "IMPOSSIBLE"  # 无法执行（主机失联）
    ALREADY_ATTEMPTED = "ALREADY_ATTEMPTED"  # 已在回滚链路中
    NOT_ATTEMPTED = "NOT_ATTEMPTED"  # 不尝试（无固件）


# ======================================================================
# 3. 错误码字典（§19.3，与 PRD 表格一一对应，共 34 条）
# ======================================================================


class ErrorCode(_StrEnum):
    # 连接与身份
    SSH_CONNECT_FAILED = "SSH_CONNECT_FAILED"
    AUTH_FAILED = "AUTH_FAILED"
    DEVICE_NOT_FOUND = "DEVICE_NOT_FOUND"
    DEVICE_LOST = "DEVICE_LOST"
    # 匹配
    PCI_ID_MISMATCH = "PCI_ID_MISMATCH"
    AMBIGUOUS_FIRMWARE_MATCH = "AMBIGUOUS_FIRMWARE_MATCH"
    NO_FIRMWARE_MATCH = "NO_FIRMWARE_MATCH"
    UNSUPPORTED_DEVICE = "UNSUPPORTED_DEVICE"
    CONTROLLER_MODE_MISMATCH = "CONTROLLER_MODE_MISMATCH"
    CONTROLLER_INDEX_DRIFT = "CONTROLLER_INDEX_DRIFT"
    #: 组件化升级（2026-10-15）：操作员点名要刷某个组件，但**该组件没有可用的刷写命令**
    #: （``products.yaml`` 未声明该组件的命令，或声明的命令未过三道自证）。
    #: 属**计划期**阻断：绝不猜命令（``fwtype`` 写错会把固件镜像刷进 CPLD 区，不可逆），
    #: 也绝不静默跳过该组件（那是"选了却不刷"的漏刷）。
    COMPONENT_COMMAND_MISSING = "COMPONENT_COMMAND_MISSING"
    # 版本
    VERSION_UNPARSABLE = "VERSION_UNPARSABLE"
    VERSION_CANONICAL_MISMATCH = "VERSION_CANONICAL_MISMATCH"
    # 配置拓扑
    CONFIG_DRIFT = "CONFIG_DRIFT"
    # 固件与工具
    FW_MISSING = "FW_MISSING"
    FW_SHA256_MISMATCH = "FW_SHA256_MISMATCH"
    TOOL_MISSING = "TOOL_MISSING"
    TOOL_VERSION_TOO_LOW = "TOOL_VERSION_TOO_LOW"
    TOOL_SHA256_MISMATCH = "TOOL_SHA256_MISMATCH"
    PERM_DENIED = "PERM_DENIED"
    #: 冷启动通道不可用（2026-10-19，JOB-20261019T075812 现场）：计划声明了
    #: power_cycle_after_upgrade，但**主控带外（BMC）与被控机本地 KCS 两条通道
    #: 都不可用** —— 刷写后唯一能把新固件激活的"断电冷启动"注定下发不出去，
    #: 那条卡只能停在"已写入、未激活"。
    #: 属**刷写前**硬阻断：代价为零（设备还没被写），绝不能为了"能激活"先刷一把。
    #: 已回填 PRD §19.2 错误码字典与 §17.1 预检表（见 §14 决策 D3，2026-10-19）。
    COLD_BOOT_CHANNEL_UNAVAILABLE = "COLD_BOOT_CHANNEL_UNAVAILABLE"
    # 环境与冲突
    ARRAY_DEGRADED = "ARRAY_DEGRADED"
    NO_SPACE = "NO_SPACE"
    TASK_CONFLICT = "TASK_CONFLICT"
    LOCK_HELD = "LOCK_HELD"
    STALE_PLAN = "STALE_PLAN"
    #: 产品表登记了 ``upgrade_command``，但实现里存在绕过该覆盖的下发点：
    #: 刷下去的命令会与产品表不一致。属**归因明确**的硬阻断，可 ``--force`` 放行
    #: （放行前必须先把 Adapter 或产品表修对）。
    PRODUCT_COMMAND_DRIFT = "PRODUCT_COMMAND_DRIFT"
    BACKUP_FAILED = "BACKUP_FAILED"
    UPLOAD_VERIFY_FAILED = "UPLOAD_VERIFY_FAILED"
    # 执行与恢复
    UPGRADE_COMMAND_FAILED = "UPGRADE_COMMAND_FAILED"
    COMMAND_TIMEOUT = "COMMAND_TIMEOUT"
    REBOOT_TIMEOUT = "REBOOT_TIMEOUT"
    HOST_UNREACHABLE = "HOST_UNREACHABLE"
    VERIFY_VERSION_MISMATCH = "VERIFY_VERSION_MISMATCH"
    # 回滚
    ROLLBACK_NO_ARTIFACT = "ROLLBACK_NO_ARTIFACT"
    ROLLBACK_PRECHECK_FAILED = "ROLLBACK_PRECHECK_FAILED"
    ROLLBACK_VERIFY_MISMATCH = "ROLLBACK_VERIFY_MISMATCH"
    #: 提交-轮询下发出去的**长任务**（flash / rollback 命令本身）返回失败。
    #: 与 ``UPGRADE_COMMAND_FAILED`` 的区别只在"是哪条命令"：这条用于
    #: ``Adapter._submit_and_poll`` 的统一出口，那条用于执行期对 flash 结果的归类。
    #: **不是 §19.3 字典里的条目**，取值与语义在本实现内自洽；
    #: 语义与 ``UPGRADE_COMMAND_FAILED`` 一致：只在越过 ``FLASH_BOUNDARY`` 之后
    #: 才会产生 → 允许触发回滚（``pre_flash=False``）。
    COMMAND_FAILED = "COMMAND_FAILED"


@dataclass(frozen=True, slots=True)
class ErrorCodeSpec:
    """一条错误码的全部契约属性（§19.3 表格的一行）。"""

    code: ErrorCode
    description: str
    blocking: BlockingLevel
    allow_force: bool
    rollback_trigger: RollbackTrigger
    report_category: ReportCategory
    pre_flash: bool
    """``True`` 表示该错误只可能发生在 FLASH_BOUNDARY 之前（失败终态应为 ABORTED/BLOCKED）。"""


_H = BlockingLevel.HARD
_HNF = BlockingLevel.HARD_NO_FORCE
_S = BlockingLevel.SOFT
_W = BlockingLevel.WARNING
_I = BlockingLevel.INFORMATIONAL

_RT = RollbackTrigger


def _spec(
    code: ErrorCode,
    description: str,
    blocking: BlockingLevel,
    rollback_trigger: RollbackTrigger,
    report_category: ReportCategory,
    *,
    allow_force: bool = False,
    pre_flash: bool = True,
) -> ErrorCodeSpec:
    return ErrorCodeSpec(
        code=code,
        description=description,
        blocking=blocking,
        allow_force=allow_force or blocking is _S,
        rollback_trigger=rollback_trigger,
        report_category=report_category,
        pre_flash=pre_flash,
    )


_C = ReportCategory


ERROR_CODES: Final[Mapping[ErrorCode, ErrorCodeSpec]] = {
    spec.code: spec
    for spec in (
        _spec(ErrorCode.SSH_CONNECT_FAILED, "SSH 连接失败", _H, _RT.NO, _C.BLOCKED),
        _spec(ErrorCode.AUTH_FAILED, "认证失败", _H, _RT.NO, _C.BLOCKED),
        _spec(ErrorCode.DEVICE_NOT_FOUND, "按稳定身份未找到设备", _H, _RT.NO, _C.BLOCKED),
        _spec(
            ErrorCode.DEVICE_LOST,
            "刷写后设备从总线消失且确认丢失",
            _I,
            _RT.MANUAL_AFTER_ATTEMPT,
            _C.DEVICE_LOST,
            pre_flash=False,
        ),
        _spec(ErrorCode.PCI_ID_MISMATCH, "PCI 身份与 Manifest 不符", _H, _RT.NO, _C.BLOCKED),
        _spec(
            ErrorCode.AMBIGUOUS_FIRMWARE_MATCH,
            "命中多个 Manifest（禁止自动选优）",
            _H,
            _RT.NO,
            _C.BLOCKED,
        ),
        _spec(ErrorCode.NO_FIRMWARE_MATCH, "无匹配 Manifest", _I, _RT.NO, _C.NO_MATCH),
        _spec(
            ErrorCode.COMPONENT_COMMAND_MISSING,
            "所选组件没有可用的刷写命令（products.yaml 未声明）",
            _H,
            _RT.NO,
            _C.BLOCKED,
        ),
        _spec(
            ErrorCode.UNSUPPORTED_DEVICE, "无对应 Adapter（只读发现）", _I, _RT.NO, _C.UNSUPPORTED
        ),
        _spec(ErrorCode.CONTROLLER_MODE_MISMATCH, "RAID/IT 模式不匹配", _H, _RT.NO, _C.BLOCKED),
        _spec(ErrorCode.CONTROLLER_INDEX_DRIFT, "cIndex 两次解析不一致", _H, _RT.NO, _C.BLOCKED),
        _spec(
            ErrorCode.VERSION_UNPARSABLE, "版本串无法解析（fail-closed）", _H, _RT.NO, _C.BLOCKED
        ),
        _spec(
            ErrorCode.VERSION_CANONICAL_MISMATCH,
            "规范化相等但原始串不等（提示级，不阻断刷写）",
            _W,
            _RT.NO,
            _C.BLOCKED,
        ),
        _spec(
            ErrorCode.CONFIG_DRIFT,
            "配置拓扑与 config.txt 不一致",
            _H,
            _RT.YES,
            _C.UPGRADE_FAILED,
            pre_flash=False,
        ),
        _spec(ErrorCode.FW_MISSING, "目标固件缺失", _H, _RT.NO, _C.BLOCKED),
        _spec(
            ErrorCode.FW_SHA256_MISMATCH, "固件哈希不符（含 flash 前复校）", _H, _RT.NO, _C.BLOCKED
        ),
        _spec(ErrorCode.TOOL_MISSING, "厂商工具不可用", _H, _RT.NO, _C.BLOCKED),
        _spec(
            ErrorCode.COLD_BOOT_CHANNEL_UNAVAILABLE,
            "冷启动通道不可用（带外不可达且被控机无 ipmitool）",
            _H,
            _RT.NO,
            _C.BLOCKED,
        ),
        _spec(
            ErrorCode.TOOL_VERSION_TOO_LOW, "工具版本低于 min_tool_version", _H, _RT.NO, _C.BLOCKED
        ),
        _spec(ErrorCode.TOOL_SHA256_MISMATCH, "下发工具副本哈希不符", _H, _RT.NO, _C.BLOCKED),
        _spec(ErrorCode.PERM_DENIED, "权限不足", _H, _RT.NO, _C.BLOCKED),
        # ⚠️ **V1.25（2026-10-06）：`ARRAY_DEGRADED` 由 SOFT 降为 WARNING** ——
        # 用户口径"允许降级操作"：阵列降级 / 重建中**不再阻断刷写**，
        # 只在预检报告与日志里留一条告警。降级后 `allow_force` 自动变 False
        # （见 `_spec`），`--force ARRAY_DEGRADED` 随之失效并会被
        # `reject_hard_force` 当成非法参数拒绝 —— 这是刻意的：它已不需要覆盖。
        _spec(
            ErrorCode.ARRAY_DEGRADED,
            "阵列降级/重建中（仅告警，不阻断）",
            _W,
            _RT.NO,
            _C.BLOCKED,
        ),
        _spec(ErrorCode.NO_SPACE, "磁盘空间不足", _S, _RT.NO, _C.BLOCKED),
        _spec(ErrorCode.TASK_CONFLICT, "本地存在冲突任务", _H, _RT.NO, _C.BLOCKED),
        _spec(ErrorCode.LOCK_HELD, "目标机设备锁被占用（禁 --force）", _HNF, _RT.NO, _C.BLOCKED),
        _spec(ErrorCode.STALE_PLAN, "计划与实时硬件快照不一致", _H, _RT.NO, _C.STALE_PLAN),
        _spec(
            ErrorCode.PRODUCT_COMMAND_DRIFT,
            "产品表的升级命令有下发点未采用（flash 前阻断）",
            _H,
            _RT.NO,
            _C.BLOCKED,
        ),
        _spec(
            ErrorCode.BACKUP_FAILED,
            "状态/配置备份失败（无现场快照即禁止刷写）",
            _H,
            _RT.NO,
            _C.BLOCKED,
        ),
        _spec(
            ErrorCode.UPLOAD_VERIFY_FAILED, "远端哈希校验失败（未触碰设备）", _H, _RT.NO, _C.ABORTED
        ),
        _spec(
            ErrorCode.UPGRADE_COMMAND_FAILED,
            "刷写命令返回失败",
            _I,
            _RT.YES,
            _C.UPGRADE_FAILED,
            pre_flash=False,
        ),
        _spec(
            ErrorCode.COMMAND_TIMEOUT,
            "命令执行超时（结果未知，先做真相确认）",
            _I,
            _RT.TRUTH_CHECK_FIRST,
            _C.UPGRADE_FAILED,
            pre_flash=False,
        ),
        _spec(
            ErrorCode.REBOOT_TIMEOUT,
            "等待主机回环超时",
            _I,
            _RT.MANUAL_ONLY,
            _C.HOST_UNREACHABLE,
            pre_flash=False,
        ),
        _spec(
            ErrorCode.HOST_UNREACHABLE,
            "重启后主机不可恢复",
            _I,
            _RT.IMPOSSIBLE,
            _C.HOST_UNREACHABLE,
            pre_flash=False,
        ),
        _spec(
            ErrorCode.VERIFY_VERSION_MISMATCH,
            "升级后版本未达目标",
            _I,
            _RT.YES,
            _C.UPGRADE_FAILED,
            pre_flash=False,
        ),
        _spec(
            ErrorCode.ROLLBACK_NO_ARTIFACT,
            "无可用备用镜像（事前软阻断告警）",
            _S,
            _RT.NOT_ATTEMPTED,
            _C.UPGRADE_FAILED,
        ),
        _spec(
            ErrorCode.ROLLBACK_PRECHECK_FAILED,
            "备用镜像预检不通过",
            _I,
            _RT.ALREADY_ATTEMPTED,
            _C.ROLLBACK_FAILED,
            pre_flash=False,
        ),
        _spec(
            ErrorCode.ROLLBACK_VERIFY_MISMATCH,
            "版本/配置与预期不符",
            _I,
            _RT.ALREADY_ATTEMPTED,
            _C.ROLLBACK_FAILED,
            pre_flash=False,
        ),
        _spec(
            ErrorCode.COMMAND_FAILED,
            "刷写命令返回失败",
            _I,
            _RT.NO,
            _C.UPGRADE_FAILED,
            # ``pre_flash=False``：它只可能由 ``_submit_and_poll`` 产生，而那条路
            # 只在 flash / rollback 命令下发之后才走得到 —— 声明成 flash 前错误码
            # 会让 ``_fail_post_flash`` 每次都给消息挂一句"归因异常"。
            pre_flash=False,
        ),
    )
}

#: 允许被 ``--force`` 覆盖的软阻断错误码（§17.1 / §21.1）。硬阻断在任何参数下都不可覆盖。
#:
#: ⚠️ 集合**必须恰为** SOFT 级错误码（有静态不变量守着，见
#: ``tests/test_force_passthrough.py``）。``ARRAY_DEGRADED`` 自 V1.25 起是 WARNING
#: （不再阻断，也就无所谓"覆盖"），因此**已从本集合移除** —— 唯一成员只剩 ``NO_SPACE``
#: 与历史遗留的 ``ROLLBACK_NO_ARTIFACT``。
FORCEABLE_ERROR_CODES: Final[Set[ErrorCode]] = frozenset(
    {ErrorCode.NO_SPACE, ErrorCode.ROLLBACK_NO_ARTIFACT}
)

#: 最高风险、必须人工介入的错误码（§14 关键约束 4 / §20 CRITICAL 项）。
#:
#: **这是"必须复核错误码"的唯一数据源**：判定函数
#: :func:`~firmware_manager.core.state.progress.needs_manual_intervention` 直接引用它，
#: 报告 / GUI / 进度快照 / 保留策略全部经那个函数判定，不再各自抄一份集合。
#: （2026-10-03 之前这里零引用，而 `progress.py` 另有一份内容更全的私有集合 ——
#: 两份迟早漂开，事实上已经漂了。）
#:
#: ``ROLLBACK_NO_ARTIFACT`` 保留在列：回滚链路已停用（2026-09-29）后新 Job 不再产生它，
#: 但**历史 Job** 里仍可能出现，清理与复核口径必须照得住旧数据。
CRITICAL_ERROR_CODES: Final[Set[ErrorCode]] = frozenset(
    {
        ErrorCode.ROLLBACK_PRECHECK_FAILED,
        ErrorCode.ROLLBACK_VERIFY_MISMATCH,
        ErrorCode.ROLLBACK_NO_ARTIFACT,
        ErrorCode.DEVICE_LOST,
        ErrorCode.HOST_UNREACHABLE,
        ErrorCode.CONFIG_DRIFT,
    }
)

#: 必须人工处置的最终状态（§29 待人工处置清单）。
#:
#: ``FAILED`` 也在列（2026-09-24 用户口径）：它的**唯一**入边是 ``ROLLBACK_DECISION``
#: 与 ``UPGRADE_FAILED``，而这两者都只在越过 ``FLASH_BOUNDARY`` 之后才可能到达 ——
#: 所以落 ``FAILED`` 恒等于"设备已被写操作触碰过、实际固件版本未知"，
#: 正是最需要人工核对的一类。
#:
#: ⚠️ **2026-10-03 修复**：本集合此前漏了 ``FAILED``，而
#: ``progress.needs_manual_intervention`` 用的是自己那份（含 ``FAILED``），
#: 于是同一个语义存在两份不同答案 —— 现场表现是
#: "GUI Dashboard 显示待人工处置 1 台，报告「风险项」却是 0 项"。
#: 现在本集合是唯一数据源，判定函数引用它。
MANUAL_INTERVENTION_FINAL_STATES: Final[Set[FinalState]] = frozenset(
    {
        FinalState.ROLLBACK_FAILED,
        FinalState.FAILED,
        FinalState.DEVICE_LOST,
        FinalState.HOST_UNREACHABLE,
    }
)

#: 最终状态 → 报告分类（一一对应，是 §20 守恒自校验的结构保证）。
FINAL_STATE_REPORT_CATEGORY: Final[Mapping[FinalState, ReportCategory]] = {
    FinalState.SUCCESS: _C.UPGRADE_SUCCESS,
    FinalState.ROLLBACK_SUCCESS: _C.ROLLBACK_SUCCESS,
    FinalState.FAILED: _C.UPGRADE_FAILED,
    FinalState.ROLLBACK_FAILED: _C.ROLLBACK_FAILED,
    FinalState.ABORTED: _C.ABORTED,
    FinalState.BLOCKED: _C.BLOCKED,
    FinalState.DEVICE_LOST: _C.DEVICE_LOST,
    FinalState.HOST_UNREACHABLE: _C.HOST_UNREACHABLE,
    FinalState.NO_MATCH: _C.NO_MATCH,
    FinalState.UNSUPPORTED: _C.UNSUPPORTED,
    FinalState.SKIPPED: _C.SKIPPED,
    FinalState.STALE_PLAN: _C.STALE_PLAN,
}

#: §20 报告分类 → 中文名（**只给人读**：``summary.html`` 的「分类计数」表）。
#:
#: 与 :class:`ReportCategory` 的 ``value`` 分开维护是刻意的：``value`` 是
#: ``summary.json`` / ``summary.csv`` 的机器接口，把它改成中文会静默破坏
#: 下游解析；而报告是给人看的，满屏英文分类在现场没人愿意读。
#: 键是报告分类（枚举本身），因此**增删分类时这里会 KeyError 而不是静默漏译**
#: —— 见 ``tests/test_report_i18n.py`` 的全集扫描。
REPORT_CATEGORY_ZH: Final[Mapping[ReportCategory, str]] = {
    _C.UPGRADE_SUCCESS: "升级成功",
    # 回滚功能已停用（2026-09-29）：两个回滚分类不再出现在报告里（取不到即退回英文码）。
    # _C.ROLLBACK_SUCCESS: "回滚成功",
    _C.UPGRADE_FAILED: "升级失败",
    # _C.ROLLBACK_FAILED: "回滚失败",
    _C.ABORTED: "中止（刷写前）",
    _C.BLOCKED: "已阻断",
    _C.DEVICE_LOST: "设备丢失",
    _C.HOST_UNREACHABLE: "主机不可达",
    _C.NO_MATCH: "无匹配固件",
    _C.UNSUPPORTED: "不支持",
    _C.SKIPPED: "已跳过",
    _C.STALE_PLAN: "计划过期",
}

#: :class:`FinalState` → 中文名（报告「最终状态」列、GUI 状态展示共用）。
FINAL_STATE_ZH: Final[Mapping[FinalState, str]] = {
    FinalState.SUCCESS: "升级成功",
    # 回滚功能已停用（2026-09-29）：两个回滚终态已不可达；即便历史 Job 里出现，
    # 也只显示英文枚举码（取不到中文即退回 ``state.value``），不再有中文「回滚」字样。
    # FinalState.ROLLBACK_SUCCESS: "回滚成功",
    FinalState.FAILED: "升级失败",
    # FinalState.ROLLBACK_FAILED: "回滚失败",
    FinalState.ABORTED: "中止（刷写前）",
    FinalState.BLOCKED: "已阻断",
    FinalState.DEVICE_LOST: "设备丢失",
    FinalState.HOST_UNREACHABLE: "主机不可达",
    FinalState.NO_MATCH: "无匹配固件",
    FinalState.UNSUPPORTED: "不支持",
    FinalState.SKIPPED: "已跳过",
    FinalState.STALE_PLAN: "计划过期",
}

# ======================================================================
# 4. 状态机不变量（§14）——转移表本身在 core/executor/fsm.py
# ======================================================================

#: 越过 FLASH_BOUNDARY 之后的状态集合：**只有处于这些状态（或由其失败而来）的 Task 才允许
#: 进入 ROLLBACK_DECISION**（约束 5）。此前的失败终态只能是 ABORTED / BLOCKED。
POST_FLASH_STATES: Final[Set[TaskFsmState]] = frozenset(
    {
        TaskFsmState.FLASH_BOUNDARY,
        TaskFsmState.UPGRADING,
        TaskFsmState.UPGRADE_FAILED,
        TaskFsmState.REBOOT_DECISION,
        TaskFsmState.REBOOT_RISK_CONFIRM,
        TaskFsmState.REBOOT_PENDING,
        TaskFsmState.REBOOTING,
        TaskFsmState.WAIT_REBOOT,
        TaskFsmState.RECONNECT,
        TaskFsmState.DEVICE_PRESENCE_PROBE,
        TaskFsmState.DEVICE_LOST_PROBE,
        TaskFsmState.VERIFYING,
        TaskFsmState.ROLLBACK_DECISION,
        TaskFsmState.ROLLBACK_PRECHECK,
        TaskFsmState.ROLLBACK_UPLOADING,
        TaskFsmState.ROLLBACK_EXECUTING,
        TaskFsmState.ROLLBACK_VERIFYING,
    }
)

#: FLASH_BOUNDARY 之前允许出现的终态（"设备未被写操作触碰"）。
PRE_FLASH_TERMINAL_STATES: Final[Set[TaskFsmState]] = frozenset(
    {
        TaskFsmState.FAILED_CONNECT,
        TaskFsmState.FAILED_DISCOVERY,
        TaskFsmState.ABORTED,
        TaskFsmState.BLOCKED,
        TaskFsmState.NO_MATCH,
        TaskFsmState.UNSUPPORTED,
        TaskFsmState.STALE_PLAN,
    }
)


class LivenessState(_StrEnum):
    """双通道（SSH + Ping + 可选 IPMI 只读电源态）探测结论（§5 / §14 / §17.3）。"""

    SSH_UP = "SSH_UP"
    PING_UP = "PING_UP"
    POWER_ON_OS_DOWN = "POWER_ON_BUT_OS_DOWN"
    ALL_DOWN = "ALL_DOWN"
    UNKNOWN = "UNKNOWN"


# ======================================================================
# 5. 命名 / 目录 / 时间 常量
# ======================================================================

#: 逻辑索引别名形态 —— **按厂商前缀白名单，不写死成 ``c0/c1``**。
#:
#: 各产品线的"编号"是**工具自己的编址方式**，形态天然不同（这是 2026-10-08 的现场教训）：
#:
#: ==========  ====================  ==========================================
#: 产品线       前缀                  来源
#: ==========  ====================  ==========================================
#: storcli64    ``c``                 ``/cN``（RAID / 三模 HBA）
#: ps3cli RAID  ``c``                 ``/cN``
#: ps3cli HBA   ``c``                 ``/cN``（与 RAID 同族）
#: ps3cli SW    ``psw``               ``/pswN``（**不是** ``/cN``）
#: sxecli       ``p``                 ``/pN``
#: sxe2cli      ``p``                 按 BDF 寻址，编号只作展示（取 BDF 功能号）
#: shcacli      ``shca``              ``-d shcaN``（**不是** ``/cN``）
#: ==========  ====================  ==========================================
#:
#: 旧值 ``^[cC]\d+$`` 只认 ``c0/c1``，于是 NIC 的 ``p0``、PCIe switch 的 ``psw0``、
#: IB 的 ``shca0`` 全被 ``Device`` 校验判"身份非法" → ``to_devices`` 抛
#: ``ValueError`` → **整台机器的发现直接失败**（NIC/IB/PCIe switch 一个都扫不出来）。
#: 这不是"某个厂商没适配"，而是把"逻辑索引"当成了"只有 c 前缀"。
#:
#: ⚠️ 本常量同时被 :func:`~firmware_manager.identity.looks_like_controller_alias`
#: 用于**拒绝**把索引当身份（device_id / host_id）。所以白名单**只收已知厂商前缀**，
#: 不能放宽成"字母+数字"——那会把 ``srv0`` / ``node1`` 这类正常主机名一起误杀。
#: ``(?i)`` 内联：消费方（``re.compile(CONTROLLER_ALIAS_PATTERN)``）不必各自加 flag。
#: 仅展示与运行时定位，**禁止**作 device_id / 主键 / 目录键。
CONTROLLER_ALIAS_PATTERN: Final[str] = r"(?i)^(?:c|p|psw|shca)\d{1,4}$"

#: 目录键安全字符集（host_id / device_id 必须匹配，否则禁止落盘）。
PATH_SAFE_ID_PATTERN: Final[str] = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"

SHA256_PATTERN: Final[str] = r"^[0-9a-fA-F]{64}$"

DEVICE_ID_PREFIX_BDF: Final[str] = "d"
DEVICE_ID_PREFIX_SERIAL: Final[str] = "s"
DEVICE_ID_PREFIX_BOARD: Final[str] = "b"

JOB_ID_PATTERN: Final[str] = r"^JOB-\d{8}T\d{6}-[A-Za-z0-9_.-]{1,32}-\d{3,}$"
#: Job ID 时间戳：UTC ``yyyymmddTHHMMSS``（**无尾随 ``Z``**）。
#: 与 :data:`JOB_ID_PATTERN` 的 ``\d{8}T\d{6}`` 段一致；``%SZ`` 会产出 ``...T101530Z-`` 而无法通过校验。
JOB_ID_TIME_FORMAT: Final[str] = "%Y%m%dT%H%M%S"
TASK_ID_PATTERN: Final[str] = r"^TASK-\d{3,}$"

#: 目标机侧设备锁（§16.1）：mkdir 原子 + owner.meta + TTL 心跳。
DEVICE_LOCK_ROOT: Final[str] = "/run/lock/fwmanager"
DEVICE_LOCK_META_NAME: Final[str] = "owner.meta"
DEVICE_LOCK_HEARTBEAT_SECONDS: Final[int] = 30
DEVICE_LOCK_TTL_SECONDS: Final[int] = 60

#: 提交-轮询执行模型（§15.3）。
REMOTE_WORK_DIR: Final[str] = "/tmp/fwmanager"
REMOTE_RC_SUFFIX: Final[str] = ".rc"
REMOTE_LOG_SUFFIX: Final[str] = ".log"

#: 「固件与工具分发」的默认目标目录（目标机上）。
#: 放在 ``/tmp`` 之下是刻意的：它是"临时铺料"，重启即失效，不会被误当成长期仓库；
#: 要长期留存就在「参数设置」里显式改到 ``/opt`` 之类的路径。
DEFAULT_DISTRIBUTE_DIR: Final[str] = f"{REMOTE_WORK_DIR}/dist"

#: 本地主机密钥信任库（SSH host key，OpenSSH ``known_hosts`` 格式）。
#: 默认放在**主控机用户目录**下，与 ``~/.ssh/known_hosts`` 分开：本工具自己记录的
#: 指纹不应污染用户用 ``ssh`` 维护的文件，反过来也一样。用 ``~`` 表示用户目录。
DEFAULT_KNOWN_HOSTS_PATH: Final[str] = "~/.fwmanager/known_hosts"

#: 备份产物文件名（§12）。
BACKUP_FILE_FIRMWARE_INFO: Final[str] = "firmware.info"
BACKUP_FILE_CONTROLLER: Final[str] = "controller.txt"
BACKUP_FILE_CONFIG: Final[str] = "config.txt"
BACKUP_FILE_RUNNING_FW: Final[str] = "running_fw.bin"
BACKUP_FILE_RUNNING_FW_SHA256: Final[str] = "running_fw.sha256"
BACKUP_FILE_SNAPSHOT_META: Final[str] = "snapshot.meta"

#: 可观测性快照（§23 / §29）：tmp + os.replace 原子写。
PROGRESS_FILE_NAME: Final[str] = "progress.json"

#: 内网带宽实测样本（工作区根，``<workspace>/bandwidth.json``）。
#: 只用于**估算**（批量能力预检的传输窗口、单台耗时里的上传阶段），
#: 不参与任何执行逻辑 —— 它是"上次传送实测到了多少"的留档，删掉不影响功能。
BANDWIDTH_FILE_NAME: Final[str] = "bandwidth.json"

#: ``plan.yaml`` Schema 版本（§11.2，向前兼容基线）。
#:
#: * ``1`` = 单组件形状：``component`` / ``firmware_id`` / ``firmware_sha256`` /
#:   ``target_version`` / ``current_version`` 平铺在条目上；
#: * ``2`` = 组件列表形状：``components[]``（组件同升，2026-10-15）。
#:
#: 版本 1 的文件**仍然读得进**（载入时提升为 1 元素 ``components``），新写出的一律为 2。
#: 反向不成立：含两个组件的版本 2 计划，旧二进制度**读不了** —— 这是有意的兼容性断点，
#: 用版本号显式表达，而不是靠字段缺失意外失败。
PLAN_VERSION_SUPPORTED: Final[int] = 2

#: 本版本**读得进**的 ``plan.yaml`` 版本（写出的永远是 :data:`PLAN_VERSION_SUPPORTED`）。
PLAN_VERSIONS_READABLE: Final[tuple[int, ...]] = (1, PLAN_VERSION_SUPPORTED)

#: Manifest 仓库完整性清单（§10.2 / §18）。
MANIFESTS_INDEX_NAME: Final[str] = "MANIFESTS.sha256"
MANIFEST_FILE_NAME: Final[str] = "manifest.yaml"

# ---- 报告产物（§20）----
REPORT_SUMMARY_JSON: Final[str] = "summary.json"
REPORT_SUMMARY_CSV: Final[str] = "summary.csv"
REPORT_SUMMARY_HTML: Final[str] = "summary.html"

#: 报告 JSON 契约版本 —— 机器消费接口（与 ``scan/plan --format json`` 同构）的兼容锚点。
#: 2 = 逐组件明细（``component_scope`` / ``components`` / ``components_half_done``，2026-10-16）。
#: 只做加法：既有字段与 CSV 列序一律不动，消费方升版本号即可感知新字段。
REPORT_SCHEMA_VERSION: Final[int] = 2

# ======================================================================
# 6. 默认阈值（集中定义，运行期由 config/settings.yaml 覆盖 —— 附录 N9）
# ======================================================================

DEFAULT_MAX_HOSTS: Final[int] = 10  # §16
DEFAULT_MAX_DEVICES_PER_HOST: Final[int] = 1  # §16
#: 每个 Task 允许的**自动**回滚次数（§14 关键约束 5，仅约束自动回滚；人工回滚不受限）。
#: 默认 **0 = 不自动回滚**：刷写失败后把设备再刷一遍（哪怕刷回旧版本）本身就是一次
#: 写操作，风险高于"停下来等人"；现场希望自动恢复时再显式调成 1（上限 3）。
DEFAULT_MAX_ROLLBACK_ATTEMPTS: Final[int] = 0
#: 「固件及工具传送」单个文件的**上传尝试次数上限**（§18）。
#:
#: 现场链路（VPN / 无线 / 跨楼）会把一条 TCP 连接在**传输中途**掐断，paramiko 把它
#: 报成一个没有 message 的裸 ``EOFError``。那不代表"传不上去"：同一份文件、同一个
#: 目标路径，重跑一次就成功了。链路本身不归本工具管，但"一次抖动就判死整台机器、
#: 还让一键升级整条流程停下"是我们可以不接受的。
#:
#: 只对**可恢复的**中断生效（``EOFError`` / 连接类 OSError / SSH 协议层中断）；
#: 权限不足、磁盘满、路径不存在、远端哈希不符一律不重试 —— 那些再传一次也一样。
#: 每次重试前先**重连**（paramiko 出错时会关掉整条 transport，不重连的"重试"必然失败），
#: 重连后先做**真相确认**（远端哈希已经对得上就不再重传），判据恒为远端 SHA256 复校。
#: 1 = 不重试。上限 5：再大只是让"链路真的断了"晚一点被发现。
DEFAULT_MAX_UPLOAD_ATTEMPTS: Final[int] = 3
DEFAULT_PLAN_MIN_MATCH_RATIO: Final[float] = 0.9  # §11.2 plan 覆盖率告警阈值
DEFAULT_POLL_INTERVAL_SECONDS: Final[int] = 5  # §15.3
DEFAULT_SSH_KEEPALIVE_SECONDS: Final[int] = 15  # §15.3
#: SSH 建连（TCP 握手 + 密钥交换 + 认证）超时：与命令超时区分开。
#: 旧实现拿 ``min(command_timeout, 30)``=30s 当建连超时，一台"根本没监听/丢包"的地址
#: 要死等 30s；批量扫描时这会显著拖慢整体。默认 15s 对"活着但慢"的 sshd 仍足够宽裕。
DEFAULT_SSH_CONNECT_TIMEOUT_SECONDS: Final[int] = 15  # §5 建连超时
DEFAULT_COMMAND_TIMEOUT_SECONDS: Final[int] = 1800  # §17 命令超时
#: **发现期（扫描）单条远程命令的执行上限**，与 §17 的 ``command_timeout`` 分开。
#:
#: 为什么必须分开：``command_timeout`` 默认 1800s（30 分钟），那个量级是给 **RAID 刷写**
#: 留的（刷写本身可能十几分钟）。而发现期跑的全是**只读**命令（``lspci`` / ``<tool> -v`` /
#: ``<tool> /call show all`` / ``lsblk``），正常在**秒级**返回。
#: 两者共用一个上限的后果：某个厂商 CLI 一旦挂住（驱动异常、``sudo -n`` 卡在密码提示、
#: ``PATH`` 上有 NFS 挂载点），**整次扫描会干等 30 分钟且不报错**——现场表现就是
#: "扫描很久、像卡死了"。60s 对只读命令是 6~60 倍余量，足够宽裕。
DEFAULT_DISCOVERY_TIMEOUT_SECONDS: Final[int] = 60
#: 发现期**工具探测**（``test -x <分发目录>/<tool>``、``command -v <tool>``）的上限。
#: 比发现期通用上限更短：纯 shell 内建 + ``test``，正常毫秒级返回，20s 已经是异常宽松。
DEFAULT_TOOL_PROBE_TIMEOUT_SECONDS: Final[int] = 20
#: 批量扫描开跑前的**TCP 建连探测**超时（秒）。
#:
#: 用来在进线程池之前把"端口压根不通"的主机剔掉 —— 否则它们各占一个并发额度、
#: 把 `connect_timeout`（默认 15s）完整耗掉（见 ``transport/reachability.py``）。
#: 2s 对局域网/同城专线足够宽裕；跨广域网的目标机本就不该用这个工具批量刷。
DEFAULT_TCP_PROBE_TIMEOUT_SECONDS: Final[float] = 2.0
DEFAULT_PREFLIGHT_TIMEOUT_SECONDS: Final[int] = 300  # §17.2 整体预检超时
DEFAULT_REBOOT_TIMEOUT_SECONDS: Final[int] = 900  # §17.3
#: **等现场执行 AC 拔电**的上限（秒），与 :data:`DEFAULT_REBOOT_TIMEOUT_SECONDS` 分开。
#:
#: 只对声明 ``ac_power_cycle_required`` 的固件生效：平台不下发任何命令，拔电时刻由现场
#: 决定（走到机柜、切断全部 AC 输入），原来与回环共用 900s 常常不够 —— 现场走到机器前
#: 就要十几分钟，预算一过机器还没断电极易被误判成"没拔电"（2026-10-27 用户口径）。
#: 默认 **3600 秒（60 分钟）** 只作用于**等拔电**这一段；一旦观测到主机离线，等回环上电
#: 仍按 :data:`DEFAULT_REBOOT_TIMEOUT_SECONDS`（900 秒）**重新起算满额**，逻辑不变。
DEFAULT_AC_POWER_OFF_TIMEOUT_SECONDS: Final[int] = 3600
DEFAULT_DEVICE_LOST_PROBE_WINDOW_SECONDS: Final[int] = 600  # §14 关键约束 7
DEFAULT_DEVICE_LOST_RESCAN_INTERVAL_SECONDS: Final[int] = 30  # §14 关键约束 7
DEFAULT_OVERALL_TASK_TIMEOUT_SECONDS: Final[int] = 3600  # §16 单 Task 整体超时
DEFAULT_RETENTION_JOBS: Final[int] = 20  # §12 保留最近 N 个 Job
DEFAULT_RETENTION_DAYS: Final[int] = 90  # §12 或 D 天
DEFAULT_DB_BUSY_TIMEOUT_MS: Final[int] = 5000  # §23
DEFAULT_ORDER_HINT_RAID: Final[int] = 100  # §16.2
DEFAULT_ORDER_HINT_HBA: Final[int] = 200
DEFAULT_ORDER_HINT_BOOT_DEVICE: Final[int] = 900  # 启动盘控制器最后刷

#: ``order_hint`` 越小越先执行；高风险（§11.4 high）设备排最后。
ORDER_HINT_MIN: Final[int] = 0
ORDER_HINT_MAX: Final[int] = 9999

# ======================================================================
# 7. CLI 退出码（§11.2 覆盖率告警 / §20 守恒校验 / 通用失败）
# ======================================================================

EXIT_OK: Final[int] = 0
EXIT_ERROR: Final[int] = 1  # 通用失败
EXIT_USAGE: Final[int] = 2  # 参数误用（click 约定）
EXIT_CONSERVATION_BROKEN: Final[int] = 3  # §20 报告计数不守恒 → 报告缺陷
EXIT_COVERAGE_BELOW_THRESHOLD: Final[int] = 4  # §11.2 matched/devices_total < 阈值
EXIT_MANUAL_INTERVENTION: Final[int] = 5  # 存在 CRITICAL 待人工处置项
EXIT_INTERRUPTED: Final[int] = 130
