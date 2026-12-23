"""Preflight Engine（PRD §17.1 / §17.2 / §17.3）——硬 / 软阻断分级。

* **硬阻断**失败 → ``BLOCKED``，**永不可被** ``--force`` **覆盖**（约束 7）；
* **软阻断**失败 → 默认 ``BLOCKED``，仅在显式 ``--force --reason "<原因>"`` 时继续，
  并写入 ``Job.force_overrides[]`` 与设备日志双留痕；
* 可覆盖集合以 :data:`~firmware_manager.constants.FORCEABLE_ERROR_CODES` 为唯一真相：
  ``ARRAY_DEGRADED`` / ``NO_SPACE`` / ``ROLLBACK_NO_ARTIFACT``。
"""

from __future__ import annotations

from .checks import PreflightCheck, PreflightEngine, PreflightItem, PreflightReport

__all__ = ["PreflightCheck", "PreflightEngine", "PreflightItem", "PreflightReport"]
