"""配置 / 状态机层面的 fail-fast 异常。

**约束 6 的边界**：DeviceAdapter 一律返回 :class:`~firmware_manager.core.models.adapter_result.AdapterResult`，
**禁止抛裸异常**。本模块的异常只用于两类场景：

1. 配置类 fail-fast（§10.2 Manifest Schema 校验、Inventory / settings 解析）——带病配置禁止进入匹配与执行；
2. 状态机非法转移（§14 关键约束 2）——非法转移必须被拒绝，而不是静默通过。

错误上下文一律挂 :class:`~firmware_manager.constants.ErrorCode`，禁止自由文本错误码。
"""

from __future__ import annotations

from .constants import ErrorCode


class FwManagerError(Exception):
    """平台内所有可预期异常的基类。"""

    error_code: ErrorCode | None = None

    def __init__(self, message: str, *, error_code: ErrorCode | None = None) -> None:
        super().__init__(message)
        if error_code is not None:
            self.error_code = error_code


class ManifestSchemaError(FwManagerError):
    """Manifest / MANIFESTS.sha256 校验失败（§10.2、§18）——拒绝加载，不进入匹配。"""


class InventoryError(FwManagerError):
    """主机清单不合法（重复 host_id、凭据明文、非法目录键等，§7）。"""


class SettingsError(FwManagerError):
    """config/settings.yaml 不合法（§附录 N9）。"""


class VersionUnparsableError(FwManagerError):
    """版本串无法解析（§2.3 第 6 条 fail-closed）——禁止猜测、禁止回退字符串比较。"""

    error_code = ErrorCode.VERSION_UNPARSABLE


class IllegalStateTransition(FwManagerError):
    """§14 状态机中未声明的转移。"""


class PlanConsistencyError(FwManagerError):
    """§11.3 计划一致性五项校验不符。"""

    error_code = ErrorCode.STALE_PLAN


class DeviceLockHeldError(FwManagerError):
    """§16.1 目标机设备锁被占用（硬阻断，禁 --force）。"""

    error_code = ErrorCode.LOCK_HELD


class ConservationError(FwManagerError):
    """§20 报告计数不守恒 —— 属报告生成缺陷，须非零退出码。"""
