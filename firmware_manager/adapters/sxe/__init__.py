"""``sxecli`` / ``sxe2cli`` 网卡适配器包（NIC 侧两个 CLI：sxecli 按端口序号，sxe2cli 按设备 BDF）。"""

from .nic import SxeNicAdapter
from .nic2 import Sxe2NicAdapter

__all__ = ["SxeNicAdapter", "Sxe2NicAdapter"]
