"""Discovery Engine（PRD §6 / §8）：调 Adapter 采集，产出标准化 ``Device`` 列表。

产物键与身份一律 ``device_id``；``controller_index_raw`` 只作当次快照（§8）。
"""

from __future__ import annotations

from .engine import DiscoveryEngine

__all__ = ["DiscoveryEngine"]
