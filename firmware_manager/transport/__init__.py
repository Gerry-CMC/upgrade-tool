"""传输层（PRD §6）：SSH / SFTP / 提交-轮询执行 / 存活探测。

Agentless：Target 侧无 Agent，全部经 SSH + SFTP（§5）。

**设备锁不在此处**：目标机侧互斥锁（§16.1）的唯一实现在
``core/executor/runner.py`` 的 ``TaskRunner._acquire_device_lock`` 系列。
历史上这里还有一个 ``DeviceLockManager``（已删除），它与 TaskRunner 各写一套
取锁脚本（marker、meta 写入是否回滚都不相同），正是"同一个事实两套实现"的隐患。
"""

from __future__ import annotations

from .executor import CommandResult, RemoteExecutor
from .liveness import LivenessProber, LivenessProbeResult
from .sftp import SFTPManager
from .ssh import SSHManager

__all__ = [
    "CommandResult",
    "LivenessProbeResult",
    "LivenessProber",
    "RemoteExecutor",
    "SFTPManager",
    "SSHManager",
]
