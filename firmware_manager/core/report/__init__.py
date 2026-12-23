"""Report Manager（PRD §20）——分类互斥守恒 + 三份产物。"""

from __future__ import annotations

from .conservation import ConservationResult, check_conservation, count_by_category
from .reporter import Reporter, ReportFormats

__all__ = [
    "ConservationResult",
    "ReportFormats",
    "Reporter",
    "check_conservation",
    "count_by_category",
]
