"""Firmware Repository —— 固件仓库文件管理（PRD §10.1 / §10.2 / §18）。

包名 ``firmware_repo`` 而非 ``firmware``：根级 ``firmware/`` 是**仓库目录**（数据），
二者同名会造成"代码包 vs 数据目录"混淆（PRD 附录 N5）。

.. code-block:: text

    firmware/
    ├── MANIFESTS.sha256          # Manifest 完整性清单，未登记即拒绝加载
    ├── RAID/Broadcom/9560-16i/
    │   ├── 6.14/{firmware.bin, manifest.yaml}   # 同时也是 2.10.0.6 的回滚兜底镜像来源
    │   └── 2.10.0.6/{firmware.bin, manifest.yaml}
    ├── HBA/  NIC/  IB/

**仓库必须同时收录"当前在役版本"与"目标版本"**（§10.1）：只收目标版本的仓库结构
等于没有回滚能力。``plan`` 阶段须输出**回滚固件覆盖率**。
"""

from __future__ import annotations

from .manifest_index import ManifestIndexEntry, ManifestIndexValidator
from .publisher import (
    DEFAULT_VERSION_REGEX,
    DEVICE_TYPE_CHOICES,
    FirmwareDraft,
    MaintenanceResult,
    PackageInfo,
    PublishResult,
    delete_package,
    describe_packages,
    known_adapters,
    publish,
    refresh_index,
    repo_report,
)
from .repository import FirmwareRepository
from .vendor_admin import VendorInfo, apply_vendor_defaults, list_vendors, rename_vendor

__all__ = [
    "DEFAULT_VERSION_REGEX",
    "DEVICE_TYPE_CHOICES",
    "FirmwareDraft",
    "FirmwareRepository",
    "MaintenanceResult",
    "ManifestIndexEntry",
    "ManifestIndexValidator",
    "PackageInfo",
    "PublishResult",
    "VendorInfo",
    "apply_vendor_defaults",
    "delete_package",
    "describe_packages",
    "known_adapters",
    "list_vendors",
    "publish",
    "refresh_index",
    "rename_vendor",
    "repo_report",
]
