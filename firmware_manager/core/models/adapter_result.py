"""``AdapterResult`` —— Adapter 统一返回契约（PRD §9）——硬约束 6。

**契约（§9 V1.1 新增）**：

1. 所有 Adapter 方法**必须返回**本模型，禁止抛裸异常或返回自由格式元组；
2. ``error_code`` **必须**取自 :class:`~firmware_manager.constants.ErrorCode`（§19.3），禁止自由文本；
3. ``raw`` 为原始命令输出，**必须是脱敏后**文本（脱敏唯一出口见 :mod:`firmware_manager.logstore.redact`）；
4. ``artifacts`` 只登记主控侧产物路径（备份 / 转储镜像 / 配置快照），目录键为 ``device_id``；
5. ``payload`` 只允许结构化数据（如发现到的设备字典），**禁止**出现可执行片段——命令一律归属 Adapter 代码（§9 D1）。
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator, model_validator
from typing_extensions import Self

from ...constants import ERROR_CODES, AdapterStatus, ErrorCode, ErrorCodeSpec
from ...logstore.redact import redact
from .base import FrozenSchemaModel

__all__ = ["AdapterResult", "short_reason"]


def short_reason(source: object, *, limit: int = 200) -> str:
    """把异常 / 命令输出压成**一行短文本**，供直接写进 ``message``。

    背景：失败的真实原因（异常文本 / stderr / CLI 输出）通常只落在 ``raw``，
    而 ``raw`` 是"审计字段"——分发报告、执行链路的 ``_transition``、GUI/CLI 全都只读
    ``message``，``raw`` 一路上被丢弃，于是界面只剩一句没用的通用摘要（"上传失败：xxx"）。
    本函数把可执行的具体原因就地提炼进 ``message``，所有读 ``message`` 的出口无需改动即可看到真因。

    取**最后一个非空行**：命令报错的有效信息通常在末尾（前面是路径 / 进度）。
    只作展示用，脱敏由调用方或 :meth:`AdapterResult` 的 ``raw`` 校验保证；这里再截一行免得刷屏。
    """
    text = str(source or "").strip()
    if not text:
        return ""
    line = next((item.strip() for item in reversed(text.splitlines()) if item.strip()), "")
    return line if len(line) <= limit else f"{line[:limit]}…"


class AdapterResult(FrozenSchemaModel):
    """Adapter 所有方法（detect / backup / upgrade / rollback / verify ...）的统一返回值。"""

    status: AdapterStatus
    error_code: ErrorCode | None = Field(default=None, description="取自 §19.3，禁止自由文本")
    message: str = Field(default="", max_length=4000, description="人类可读摘要，不得含凭据")
    raw: str | None = Field(default=None, description="原始命令输出（脱敏后），供审计与解析回归")
    artifacts: tuple[Path, ...] = Field(default_factory=tuple, description="主控侧产物路径")
    payload: Mapping[str, Any] = Field(
        default_factory=dict, description="结构化附加数据，禁止可执行片段"
    )

    @field_validator("raw")
    @classmethod
    def _raw_must_be_masked(cls, value: str | None) -> str | None:
        """防御式再脱敏：Adapter 侧已脱敏，落地前统一再过一次唯一出口（§19.1）。"""
        return redact(value) if value else value

    @model_validator(mode="after")
    def _status_and_code_consistency(self) -> Self:
        if self.status is AdapterStatus.SUCCESS and self.error_code is not None:
            msg = "SUCCESS 结果不得携带 error_code"
            raise ValueError(msg)
        if self.status is not AdapterStatus.SUCCESS and self.error_code is None:
            msg = f"{self.status.value} 结果必须携带 error_code（约束 6：禁止自由文本错误）"
            raise ValueError(msg)
        return self

    # ---------------- 构造便捷入口（Core / Adapter 统一使用，避免手搓字段）----------------
    @classmethod
    def ok(
        cls,
        *,
        message: str = "",
        raw: str | None = None,
        artifacts: tuple[Path, ...] = (),
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        return cls(
            status=AdapterStatus.SUCCESS,
            message=message,
            raw=raw,
            artifacts=artifacts,
            payload=payload or {},
        )

    @classmethod
    def _from_status(
        cls,
        status: AdapterStatus,
        code: ErrorCode,
        message: str,
        raw: str | None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        if code not in ERROR_CODES:  # pragma: no cover - pydantic 已拦
            msg = f"未知错误码：{code}"
            raise ValueError(msg)
        return cls(status=status, error_code=code, message=message, raw=raw, payload=payload or {})

    @classmethod
    def failed(
        cls,
        code: ErrorCode,
        message: str,
        *,
        raw: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        """失败结果。``payload`` 供调用方带上**结构化的判定依据**（如"目标机上没有存储控制器"），
        展示层据此给出一句话结论 —— 从 message 里正则抠结论是不可接受的脆弱做法。"""
        return cls._from_status(AdapterStatus.FAILED, code, message, raw, payload)

    @classmethod
    def blocked(
        cls,
        code: ErrorCode,
        message: str,
        *,
        raw: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        return cls._from_status(AdapterStatus.BLOCKED, code, message, raw, payload)

    @classmethod
    def not_supported(
        cls,
        code: ErrorCode,
        message: str,
        *,
        raw: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        return cls._from_status(AdapterStatus.NOT_SUPPORTED, code, message, raw, payload)

    # ---------------- 语义辅助 ----------------
    @property
    def is_success(self) -> bool:
        return self.status is AdapterStatus.SUCCESS

    @property
    def is_blocked(self) -> bool:
        return self.status is AdapterStatus.BLOCKED

    @property
    def spec(self) -> ErrorCodeSpec | None:
        """错误码契约属性（阻断级别 / 可否 force / 报告分类）。"""
        return ERROR_CODES.get(self.error_code) if self.error_code else None

    @property
    def is_forceable(self) -> bool:
        """硬阻断永不可覆盖（约束 7）—— :data:`~firmware_manager.constants.ERROR_CODES` 决定，不看参数。"""
        spec = self.spec
        return bool(spec and spec.allow_force and spec.blocking.value == "SOFT")

    def to_log_fields(self) -> dict[str, str]:
        """给 :class:`LogManager` 的字段字典（§19.1 字段清单）。"""
        return {
            "result": self.status.value,
            "error_code": self.error_code.value if self.error_code else "",
            "message": redact(self.message),
        }
