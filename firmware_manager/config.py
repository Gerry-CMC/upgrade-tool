"""统一配置体系（PRD 附录 N9）——超时 / 并发 / 保留 / 阈值的单一来源。

默认值全部取自 :mod:`firmware_manager.constants`，``config/settings.yaml`` 只做覆盖。

**不可覆盖项**（安全护栏，配置里出现即 fail-fast）：

* SQLite WAL 与 ``busy_timeout``：始终开启（§23）；
* 软阻断留痕：``--force`` 必带 ``--reason``（§17.1）；
* 重启逐台确认：执行期是否重启只由计划条目 ``reboot_after_upgrade``（操作员在第 2 步的
  必选）决定，永不接受全局放行，也不接受固件 Manifest 的 ``reboot_required`` 覆盖（§17.3）；
* 硬阻断可覆盖性：硬阻断永不可被 force（约束 7）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Final, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing_extensions import Self

from .constants import (
    DEFAULT_AC_POWER_OFF_TIMEOUT_SECONDS,
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    DEFAULT_DB_BUSY_TIMEOUT_MS,
    DEFAULT_DEVICE_LOST_PROBE_WINDOW_SECONDS,
    DEFAULT_DEVICE_LOST_RESCAN_INTERVAL_SECONDS,
    DEFAULT_DISCOVERY_TIMEOUT_SECONDS,
    DEFAULT_DISTRIBUTE_DIR,
    DEFAULT_MAX_DEVICES_PER_HOST,
    DEFAULT_MAX_HOSTS,
    DEFAULT_MAX_ROLLBACK_ATTEMPTS,
    DEFAULT_MAX_UPLOAD_ATTEMPTS,
    DEFAULT_OVERALL_TASK_TIMEOUT_SECONDS,
    DEFAULT_PLAN_MIN_MATCH_RATIO,
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_PREFLIGHT_TIMEOUT_SECONDS,
    DEFAULT_REBOOT_TIMEOUT_SECONDS,
    DEFAULT_RETENTION_DAYS,
    DEFAULT_RETENTION_JOBS,
    DEFAULT_SSH_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_SSH_KEEPALIVE_SECONDS,
    DEVICE_LOCK_HEARTBEAT_SECONDS,
    DEVICE_LOCK_ROOT,
    DEVICE_LOCK_TTL_SECONDS,
    FORCEABLE_ERROR_CODES,
    ErrorCode,
)
from .errors import SettingsError
from .estimates import DEFAULT_NETWORK_KBPS

__all__ = ["Settings", "load_settings"]

#: 配置中禁止出现的键（出现即 fail-fast，防止用配置关掉安全护栏）。
FORBIDDEN_SETTING_KEYS: Final[frozenset[str]] = frozenset(
    {
        "disable_wal",
        "disable_redact",
        "force_hard_blocks",
        "allow_downgrade",
        "yes_all_reboot",
        "auto_reboot_all",
        "skip_sha256",
        "skip_plan_consistency",
    }
)


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExecutionSettings(_Section):
    max_hosts: int = Field(default=DEFAULT_MAX_HOSTS, ge=1, le=500)
    max_devices_per_host: int = Field(default=DEFAULT_MAX_DEVICES_PER_HOST, ge=1, le=64)
    keep_going: bool = True  # §16.3 默认 keep-going
    max_rollback_attempts: int = Field(default=DEFAULT_MAX_ROLLBACK_ATTEMPTS, ge=0, le=3)
    #: 「固件及工具传送」单个文件的上传尝试次数上限（见 ``constants.py`` 的说明）。
    #: 只对**可恢复**的传输中断生效；1 = 不重试。故意**不放进**「参数设置」表单：
    #: 默认值已覆盖现场网络抖动，而把它暴露成一个旋钮只会诱使有人把它调成 1 来"提速"。
    max_upload_attempts: int = Field(default=DEFAULT_MAX_UPLOAD_ATTEMPTS, ge=1, le=5)
    #: 「固件与工具分发」的默认目标目录（**目标机上**的绝对路径）。
    #: 校验放在 :func:`~firmware_manager.distribute.resolve_remote_dir` 里，
    #: 与 GUI/CLI 共用同一口径 —— 这个值最终会进远端 `mkdir -p`，
    #: 多一处各自校验就多一个"某条路径没被检查"的口子。
    distribute_dir: str = DEFAULT_DISTRIBUTE_DIR
    #: 估算用的链路带宽（KB/s）。**只用于估算**（批量能力预检的传输窗口、
    #: 单台耗时里的上传阶段），不参与任何执行逻辑。
    #: ⚠️ 2026-10-02：本字段已**不再是可调项**（「参数设置」里的「内网带宽」已移除）。
    #: 估算一律以自动实测的真实吞吐为准（见 :mod:`firmware_manager.bandwidth`）；
    #: 这个值只在**没有任何实测样本**时作为兜底口径。字段保留以兼容既有 settings.yaml。
    network_kbps: int = Field(default=DEFAULT_NETWORK_KBPS, ge=64, le=10_000_000)

    @field_validator("distribute_dir")
    @classmethod
    def _distribute_dir_is_safe(cls, value: str) -> str:
        from .distribute import resolve_remote_dir

        return resolve_remote_dir(value)


class TimeoutSettings(_Section):
    poll_interval: int = Field(default=DEFAULT_POLL_INTERVAL_SECONDS, ge=1)  # §15.3
    ssh_keepalive: int = Field(default=DEFAULT_SSH_KEEPALIVE_SECONDS, ge=0)  # §15.3
    connect_timeout: int = Field(default=DEFAULT_SSH_CONNECT_TIMEOUT_SECONDS, ge=1)  # §5 建连超时
    command_timeout: int = Field(default=DEFAULT_COMMAND_TIMEOUT_SECONDS, ge=30)  # §17
    #: **发现期（扫描）单条命令上限**，与 ``command_timeout`` 分开（见 constants 里的说明）。
    #: 只读命令正常在秒级返回；不分开的话一个挂住的厂商 CLI 会让扫描干等 30 分钟。
    discovery_timeout: int = Field(default=DEFAULT_DISCOVERY_TIMEOUT_SECONDS, ge=10)
    preflight_timeout: int = Field(default=DEFAULT_PREFLIGHT_TIMEOUT_SECONDS, ge=10)  # §17.2
    reboot_timeout: int = Field(default=DEFAULT_REBOOT_TIMEOUT_SECONDS, ge=60)  # §17.3
    #: **等现场执行 AC 拔电**的上限（秒）。只对声明 ``ac_power_cycle_required`` 的固件生效：
    #: 平台不下发任何命令，拔电时刻由现场决定。与 ``reboot_timeout`` 是**两段独立预算** ——
    #: 观测到主机离线后，等回环上电仍按 ``reboot_timeout``（默认 900s）重新起算满额，
    #: 所以调大本项**不会**放宽回环等待（2026-10-27 用户口径）。
    ac_power_off_timeout: int = Field(default=DEFAULT_AC_POWER_OFF_TIMEOUT_SECONDS, ge=60)
    overall_task_timeout: int = Field(default=DEFAULT_OVERALL_TASK_TIMEOUT_SECONDS, ge=60)
    device_lost_probe_window: int = Field(
        default=DEFAULT_DEVICE_LOST_PROBE_WINDOW_SECONDS, ge=0
    )  # §14
    device_lost_rescan_interval: int = Field(
        default=DEFAULT_DEVICE_LOST_RESCAN_INTERVAL_SECONDS, ge=5
    )


class LockSettings(_Section):
    """§16.1 目标机侧设备锁。**锁永远启用**，无关闭开关。"""

    root: str = DEVICE_LOCK_ROOT
    heartbeat_interval: int = Field(default=DEVICE_LOCK_HEARTBEAT_SECONDS, ge=5)
    ttl: int = Field(default=DEVICE_LOCK_TTL_SECONDS, ge=15)

    @model_validator(mode="after")
    def _ttl_must_exceed_heartbeat(self) -> Self:
        if self.ttl <= self.heartbeat_interval:
            msg = "lock.ttl 必须大于 heartbeat_interval，否则健康锁会被误判为陈旧锁抢占"
            raise ValueError(msg)
        return self


class RetentionSettings(_Section):
    """§12 / §19.1 保留策略。**未闭环高危 Job 一律豁免**，无关闭开关。"""

    keep_jobs: int = Field(default=DEFAULT_RETENTION_JOBS, ge=1)
    keep_days: int = Field(default=DEFAULT_RETENTION_DAYS, ge=1)
    exempt_unclosed_jobs: bool = True

    @model_validator(mode="after")
    def _exemption_cannot_be_disabled(self) -> Self:
        if not self.exempt_unclosed_jobs:
            msg = "exempt_unclosed_jobs=false 不被允许：清理会先于人工处置销毁现场证据与备份产物（§12 R33）"
            raise ValueError(msg)
        return self


class PlanSettings(_Section):
    min_match_ratio: float = Field(default=DEFAULT_PLAN_MIN_MATCH_RATIO, gt=0, le=1)  # §11.2
    default_output: str = "plan.yaml"


class DatabaseSettings(_Section):
    path: str = "firmware_manager.db"
    busy_timeout_ms: int = Field(default=DEFAULT_DB_BUSY_TIMEOUT_MS, ge=0)
    journal_mode: str = "WAL"

    @field_validator("journal_mode")
    @classmethod
    def _wal_only(cls, value: str) -> str:
        if value.upper() != "WAL":
            msg = "journal_mode 只能是 WAL（§23 并发写安全）"
            raise ValueError(msg)
        return value.upper()


class SecuritySettings(_Section):
    """§19.1 脱敏规则扩展位；规则本身不可关闭。"""

    extra_redact_patterns: tuple[str, ...] = ()
    forceable_error_codes: tuple[ErrorCode, ...] = tuple(
        sorted(FORCEABLE_ERROR_CODES, key=lambda c: c.value)
    )

    #: 主机密钥（SSH host key）策略。**这是"能不能连上"的开关，不是可选的加固项**：
    #:
    #: * ``accept_new``（默认，TOFU / trust-on-first-use）：目标机密钥**首次**连接时
    #:   记录到本地信任库（``known_hosts_path``）并打印一条提醒；**从第二次起严格比对**，
    #:   密钥变了立刻拒绝连接（防中间人）。现场绝大多数机器从没被 ``ssh`` 连过，
    #:   若首次就要求预置指纹，工具在交付现场一台都连不上 —— 这是刻意的默认值。
    #: * ``strict``：未记录的主机一律拒绝，必须先在清单里填 ``known_hosts_fingerprint``
    #:   （或让 ``~/.ssh/known_hosts`` 里已有该主机）。金融/涉密环境用这个。
    #:
    #: 无论哪种策略，**密钥与已记录值不一致时都是硬失败**，不存在"自动覆盖"。
    host_key_policy: Literal["accept_new", "strict"] = "accept_new"

    #: 本地主机密钥信任库路径（``accept_new`` 记录的落点）。空串 = 默认位置。
    #: 用 OpenSSH ``known_hosts`` 格式，可直接用 ``ssh-keygen -F <地址> -f <本文件>`` 查看。
    known_hosts_path: str = ""

    @field_validator("forceable_error_codes")
    @classmethod
    def _only_soft_codes(cls, value: tuple[ErrorCode, ...]) -> tuple[ErrorCode, ...]:
        illegal = sorted({c.value for c in value if c not in FORCEABLE_ERROR_CODES})
        if illegal:
            msg = (
                f"以下错误码不可配置为可 force：{illegal}"
                "（只有 SOFT 级才能覆盖，硬阻断与已降为告警的 ARRAY_DEGRADED 都不行，§17.1 约束 7）"
            )
            raise ValueError(msg)
        return value


class Settings(_Section):
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    timeout: TimeoutSettings = Field(default_factory=TimeoutSettings)
    lock: LockSettings = Field(default_factory=LockSettings)
    retention: RetentionSettings = Field(default_factory=RetentionSettings)
    plan: PlanSettings = Field(default_factory=PlanSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)


def _iter_keys(node: object) -> set[str]:
    if isinstance(node, dict):
        found: set[str] = set()
        for key, value in node.items():
            found.add(str(key))
            found |= _iter_keys(value)
        return found
    if isinstance(node, list | tuple):
        return {name for item in node for name in _iter_keys(item)}
    return set()


def load_settings(path: Path | None = None) -> Settings:
    """加载配置；文件缺失返回默认值，内容不合法即 :class:`SettingsError`（fail-fast）。"""
    if path is None or not Path(path).is_file():
        return Settings()
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:  # pragma: no cover - 交由上层转 CLI 错误
        msg = f"settings.yaml 解析失败：{exc}"
        raise SettingsError(msg) from exc
    if not isinstance(raw, dict):
        msg = "settings.yaml 顶层必须是映射"
        raise SettingsError(msg)
    illegal = FORBIDDEN_SETTING_KEYS & _iter_keys(raw)
    if illegal:
        msg = f"settings.yaml 含被禁止的配置项（安全护栏不可关闭）：{sorted(illegal)}"
        raise SettingsError(msg)
    try:
        return Settings.model_validate(raw)
    except Exception as exc:
        msg = f"settings.yaml 校验失败：{exc}"
        raise SettingsError(msg) from exc
