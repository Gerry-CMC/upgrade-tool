"""Linkdata / ZKTL / Stars 的 ``ps3cli`` 适配器包。

三个类共用同一个 ``ps3cli`` 解析器（``raid.py``），按设备类型分子类：
RAID 与 HBA 用 ``/cx`` 编址，PCIe Switch 用 ``/pswx``。
"""

from .hba import Ps3HBAAdapter
from .raid import LinkdataRAIDAdapter
from .switch import Ps3SwitchAdapter

__all__ = ["LinkdataRAIDAdapter", "Ps3HBAAdapter", "Ps3SwitchAdapter"]
