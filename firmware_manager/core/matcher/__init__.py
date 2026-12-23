"""Firmware Matcher（PRD §11.1）——硬件与固件匹配，**歧义即阻断**。"""

from __future__ import annotations

from .matcher import Matcher, MatchOutcome, MatchResult

__all__ = ["MatchOutcome", "MatchResult", "Matcher"]
