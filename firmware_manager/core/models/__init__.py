"""核心数据模型统一出口（PRD §7 / §8 / §9 / §10.2 / §11.2 / §13 / §23）。"""

from __future__ import annotations

from .adapter_result import AdapterResult
from .base import FrozenSchemaModel, UtcDatetime, ensure_utc
from .device import BootDeviceState, Device
from .host import Host, InventoryDocument
from .job import ForceOverride, UpgradeJob
from .manifest import (
    SUPPORTED_MANIFEST_VERSIONS,
    FirmwareManifest,
    Identity,
    PciIdentity,
    RollbackSpec,
)
from .plan import PlanScope, PlanSummary, UpgradePlanDocument, UpgradePlanEntry
from .task import UpgradeTask
from .task_event import TaskEvent, TaskEventName

__all__ = [
    "AdapterResult",
    "BootDeviceState",
    "Device",
    "FirmwareManifest",
    "ForceOverride",
    "FrozenSchemaModel",
    "Host",
    "Identity",
    "InventoryDocument",
    "PciIdentity",
    "PlanScope",
    "PlanSummary",
    "RollbackSpec",
    "SUPPORTED_MANIFEST_VERSIONS",
    "TaskEvent",
    "TaskEventName",
    "UpgradeJob",
    "UpgradePlanDocument",
    "UpgradePlanEntry",
    "UpgradeTask",
    "UtcDatetime",
    "ensure_utc",
]
