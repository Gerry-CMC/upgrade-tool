"""Log Manager（PRD §19）——结构化日志、脱敏、保留策略与豁免。

包名 ``logstore`` 而非 ``logging``：与标准库 ``logging`` 同名易造成导入歧义（附录 N5）。

每条日志字段：``timestamp、job_id、task_id、host_id、device_id、stage、command（脱敏后）、
return_code、stdout、stderr、error_code、result``。

**目录键为 ``device_id``，禁止 ``c0``**（§19.1 R25）—— ``c0`` 漂移会让 Recovery Scan
把产物挂到错误设备。 ``c0`` 仅允许出现在 ``snapshot.meta`` 与展示字段中。
"""

from __future__ import annotations

from .log_manager import LogManager, LogRecord
from .retention import CleanupPlan, RetentionPolicy

__all__ = ["CleanupPlan", "LogManager", "LogRecord", "RetentionPolicy"]
