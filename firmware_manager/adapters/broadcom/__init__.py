"""Broadcom RAID / HBA 适配器（V1.0 交付范围，§9）。

命令归属：``storcli64`` / ``sas4ircu`` 的命令模板、参数拼装与输出解析**全部写在本包代码内**，
Manifest 只提供 ``tool`` / ``min_tool_version`` / ``params`` 等数据（§9 决策 D1）。
"""

from __future__ import annotations

from .hba import BroadcomHBAAdapter
from .raid import BroadcomRAIDAdapter

__all__ = ["BroadcomHBAAdapter", "BroadcomRAIDAdapter"]
