"""Inventory（PRD §7）：主机清单加载、凭据解析与安全写回。"""

from __future__ import annotations

from .excel import COLUMNS, ImportResult, export_hosts, export_template, import_into, read_rows
from .loader import InventoryLoader, resolve_host_subset
from .writer import HostDraft, InventoryEditor, draft_from_host

__all__ = [
    "COLUMNS",
    "HostDraft",
    "ImportResult",
    "InventoryEditor",
    "InventoryLoader",
    "draft_from_host",
    "export_hosts",
    "export_template",
    "import_into",
    "read_rows",
    "resolve_host_subset",
]
