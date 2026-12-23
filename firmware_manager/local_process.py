"""``run_local`` —— 本地子进程的**唯一入口**（Windows 打包后不许弹黑窗）。

**为什么要有这个文件**（2026-10-14 现场反馈："被控机重启时主控机闪 cmd ping 窗口"）：

主控把工具打成 ``FirmwareManager.exe``（``packaging/FirmwareManager.spec`` 里
``console=False``），那是一个**没有控制台**的 GUI 子系统进程。它再
``subprocess.run(["ping", ...])`` 时，``ping.exe`` 是控制台子系统程序：父进程没有
控制台可供继承，Windows 就会**新分配一个控制台窗口**并显示出来。
``capture_output=True`` 只重定向标准流，**并不**阻止窗口被分配 —— 这是最容易被
误判成"已经捕获输出就不会有窗口"的地方。

现场表现：被控机重启期间，``TaskRunner._wait_until_reachable`` 每
``timeout.device_lost_rescan_interval`` 秒（默认 30）探一次存活，于是主控机上每半分钟
闪一次 cmd 黑窗，一直闪到主机回环（预算上限 ``reboot_timeout``，默认 900 秒）；
配了 BMC 的主机还会多闪一次 ``ipmitool``。现场第一反应是"中了病毒"。

唯一正确的做法是给子进程加 ``CREATE_NO_WINDOW``。但"记得加"靠不住（本次缺陷就是
漏加），所以规定：**本地子进程一律走 :func:`run_local`**，业务代码里不要再出现裸的
``subprocess.run``。

边界：本模块只回答"**怎么起**一个本地进程"，不回答"起什么"；远端命令仍走
``transport/ssh.py``（agentless，不经过本地 shell，本来就没有黑窗问题）。
"""

from __future__ import annotations

import os
import subprocess
from typing import Any

__all__ = ["run_local"]

#: ``CREATE_NO_WINDOW`` = 0x08000000。``subprocess`` 只在 Windows 上暴露同名常量，
#: 而 Linux 主控同样要 import 本模块，所以取不到时回退字面值 —— ``getattr`` 的默认
#: 参数在这里同时兼顾"跨平台 import"与"非 Windows 分支根本用不到"两件事。
_CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def run_local(
    command: list[str],
    *,
    timeout: float,
    text: bool = False,
) -> subprocess.CompletedProcess[Any]:
    """跑一个**本地**只读子进程；在任何平台上都不弹控制台窗口。

    固定 ``capture_output=True``（不占父进程标准流）与 ``shell=False``
    （不接受 shell 注入面，也与 ``transport`` 层的既有口径一致）。
    异常**不**在这里吞：工具不存在 / 超时由调用方按既有写法处理
    （``OSError`` / ``subprocess.SubprocessError``）。

    ``creationflags`` 只在 Windows 上传：POSIX 的 ``subprocess`` 要求该参数为 0，
    显式留空，顺带避免"这个常量在所有平台都存在"的误读。
    """
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    return subprocess.run(
        command,
        capture_output=True,
        text=text,
        timeout=timeout,
        check=False,
        shell=False,
        **kwargs,
    )
