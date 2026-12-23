"""厂商适配器包。

**支持哪些型号由 ``config/products.yaml`` 决定**（它的 ``tool`` + ``device_type``
经 :mod:`firmware_manager.adapters.families` 解析到这里的某个类）。本包不含"交付清单"
—— 清单会与 products.yaml 漂移，而两者不一致时的症状是"表里有的型号刷不动"。

导入本包即完成 Adapter 注册（副作用注册，保持 ``manifest.yaml`` 的 ``adapter:`` 名称可用）。
"""

from __future__ import annotations

from .base import AdapterCapabilities, DeviceAdapter
from .mock import FaultPlan, MockAdapter
from .registry import (
    ADAPTER_REGISTRY,
    get_adapter,
    register_adapter,
    supported_device_types,
)

__all__ = [
    "ADAPTER_REGISTRY",
    "AdapterCapabilities",
    "DeviceAdapter",
    "FaultPlan",
    "MockAdapter",
    "get_adapter",
    "register_adapter",
    "supported_device_types",
]


def load_builtin_adapters() -> None:
    """显式加载内置 Adapter（避免依赖 import 顺序；CLI 启动时调用一次）。"""
    from . import (
        broadcom,  # noqa: F401
        mock,  # noqa: F401
    )
