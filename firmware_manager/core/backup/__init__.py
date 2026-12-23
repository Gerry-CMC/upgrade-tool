"""Backup Manager（PRD §12）——升级前硬件现场快照，回滚的第一道保障。"""

from __future__ import annotations

from .manager import BackupManager, BackupSet

__all__ = ["BackupManager", "BackupSet"]
