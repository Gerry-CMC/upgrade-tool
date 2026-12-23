"""Verify Engine（PRD §2.5 / §12 / §14）——**双重验证**与配置拓扑校验。

不能只根据 ``upgrade command return code = 0`` 判成功：必须重新 Discovery，读取实际固件版本再比对。
V1.0 的判据是**三重**（§12 闭环要求 + §14）：

1. 版本一致（``version_compare(actual, target) == 0``，禁止字符串比较）；
2. 控制器 / 链路健康；
3. 配置拓扑与 ``config.txt`` 一致（VD 数量与 RAID level、PD 成员数与位置、控制器状态）。
"""

from __future__ import annotations

from .verifier import VerifyEngine, VerifyVerdict

__all__ = ["VerifyEngine", "VerifyVerdict"]
