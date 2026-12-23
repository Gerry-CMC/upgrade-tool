"""Linkdata HBA（2230 / 2213 / 2120 系列）—— 同一 ``ps3cli`` 的 HBA 设备类型。

**为什么是子类而不是复制一份**：真机实测（srv-003 / 2230-18i）表明 HBA 与 RAID
走的是**同一个命令族与同一套输出结构**：

* 发现：``ps3cli /call show all`` 打出 ``Controller = N`` / ``PCI Address =`` /
  ``Firmware Version =`` / ``Serial Number =`` / ``Product Name =``，
  与 RAID 控制器逐字段同形（``Product Name`` 为 ``2230-18i``、``Chip Name`` 为 ``IOC 2250``）；
* 刷写：``ps3cli /cx download file=<path> [fwtype=<val>] [ResetNow]`` 与 RAID 同一条。

所以本类只覆写"我是哪种设备类型"，解析与命令模板全部继承 ——
重复一份 900 行的解析器只会让两边各自漂移。

⚠️ **ZKTL / Stars 的 HBA 型号也映射到这里**（见 ``adapters/families.py``），
但**没有对应测试硬件**，其输出格式是否与 Linkdata 完全一致未经验证。
若某型号扫不出设备，先怀疑这里：应为它单开一个实现，而不是改本类。
"""

from __future__ import annotations

from ...constants import DeviceType
from ..registry import register_adapter
from .raid import LinkdataRAIDAdapter

__all__ = ["Ps3HBAAdapter"]


@register_adapter
class Ps3HBAAdapter(LinkdataRAIDAdapter):
    """Linkdata / ZKTL / Stars 的 ``ps3cli`` HBA 系列（2230-18i 等）。"""

    name = "Ps3HBAAdapter"
    supported_device_types = (DeviceType.HBA.value,)
