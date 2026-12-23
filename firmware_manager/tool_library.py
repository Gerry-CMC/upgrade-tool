"""主控机上的**厂商工具库**（V1.5）。

现场要分发的东西有两类：固件镜像（在 ``firmware/`` 仓库里，有 manifest 管着）
和**厂商 CLI 工具**（``storcli64`` / ``arcconf`` / ``ps3cli`` …）。
后者以前没有"存放位置" —— 每次分发都要在文件对话框里现找一遍本地路径，
换个人、换台机器就得重新找，还常常找不到同一版本。

所以给工具一个固定的家：

.. code-block:: text

    firmware/                 # 固件仓库根
    ├── MANIFESTS.sha256
    ├── RAID/Broadcom/9560-16i/...
    └── tools/                # ← 主控工具库（本模块管的就是这里）
        ├── storcli64
        ├── arcconf
        └── ps3cli

**为什么放在固件仓库根下**：``FirmwareRepository.tool_copy()`` 早就在
``<仓库根>/tools/<tool>`` 找升级要用的工具（见其第三个候选），放这里让
"上传一次"同时服务于两件事 —— 分发时能勾选，升级时 adapter 也能自动带过去。

工具库只是**文件柜**：它不解析工具、不做版本判断、不进任何状态机，
失败也就只是"这个文件没拷进去"。
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Final

__all__ = [
    "TOOL_LIBRARY_DIRNAME",
    "ToolEntry",
    "collect_library_tool_items",
    "delete_tool",
    "import_tool",
    "list_tools",
    "tool_library_dir",
]

#: 工具库目录名（相对固件仓库根）。
TOOL_LIBRARY_DIRNAME: Final[str] = "tools"

#: 拷进工具库后给的权限：厂商 CLI 必须**可执行**，否则送到目标机上也跑不起来。
_TOOL_MODE: Final[int] = 0o755

#: 拒绝拷进工具库的扩展名（避免把固件仓���的 manifest 之类误当工具）。
_BLOCKED_SUFFIXES: Final[frozenset[str]] = frozenset({".yaml", ".yml", ".json", ".sha256"})


@dataclass(frozen=True, slots=True)
class ToolEntry:
    """工具库里的一项（界面上就是一行：名字 + 大小 + 绝对路径）。"""

    name: str
    path: Path
    size: int

    @property
    def size_mb(self) -> str:
        return f"{self.size / 1024 / 1024:.1f} MB"


def tool_library_dir(repo_root: str | Path) -> Path:
    """工具库目录（``<固件仓库根>/tools``）——**不自动创建**。

    读取时不建目录是刻意的：仓库还没初始化就凭空多出一个空 ``tools/``，
    会让"这个仓库到底有没有工具"变得说不清。
    """
    return Path(repo_root) / TOOL_LIBRARY_DIRNAME


def list_tools(repo_root: str | Path) -> tuple[ToolEntry, ...]:
    """列出工具库里的文件（按名字排序；目录不算工具）。"""
    base = tool_library_dir(repo_root)
    if not base.is_dir():
        return ()
    entries = [
        ToolEntry(name=child.name, path=child, size=child.stat().st_size)
        for child in sorted(base.iterdir(), key=lambda item: item.name)
        if child.is_file()
    ]
    return tuple(entries)


def import_tool(repo_root: str | Path, source: str | Path, *, overwrite: bool = True) -> Path:
    """把本地一个厂商工具**上传（拷贝）到主控的工具库**。

    * 目录不存在时自动建（第一次上传就是这么发生的）；
    * 只拷文件，不跟目录；同名默认覆盖（"重新上传同一版本"就是覆盖）；
    * 拷完赋 ``0755`` —— 厂商 CLI 不可执行的话，送到目标机上也只是个文件。

    :raises ValueError: 源不是文件、名字不合法、或目标已存在且不允许覆盖。
    """
    src = Path(source)
    if not src.is_file():
        msg = f"不是文件（或文件不存在）：{src}"
        raise ValueError(msg)
    name = src.name
    if name.startswith(".") or Path(name).suffix.lower() in _BLOCKED_SUFFIXES:
        msg = f"这不像一个可执行工具：{name}（不接受隐藏文件与 .yaml/.json/.sha256）"
        raise ValueError(msg)

    base = tool_library_dir(repo_root)
    base.mkdir(parents=True, exist_ok=True)
    target = base / name
    if target.exists() and not overwrite:
        msg = f"工具库里已经有同名文件：{name}（勾选“覆盖”后重试）"
        raise ValueError(msg)
    shutil.copy2(src, target)
    os.chmod(target, _TOOL_MODE)
    return target


def delete_tool(repo_root: str | Path, name: str) -> bool:
    """从工具库里删掉一个工具。返回是否真的删了（本来就没有 → ``False``）。"""
    base = tool_library_dir(repo_root)
    target = base / Path(name).name  # 只取文件名：不允许借名字穿越出工具库
    if not target.is_file() or target.parent.resolve() != base.resolve():
        return False
    target.unlink()
    return True


def collect_library_tool_items(repo_root: str | Path, names) -> tuple:
    """把工具库里**指定名字**的几项转成待分发项（复用 :func:`collect_tool_items`）。

    放在这里而不是让界面自己拼路径：工具的 SHA256、远端名、``0755`` 权限
    都得与"手工添加本地文件"那条路完全一致，否则同一个工具会传成两份。
    """
    from .distribute import collect_tool_items

    wanted = set(names)
    paths = [entry.path for entry in list_tools(repo_root) if entry.name in wanted]
    return collect_tool_items(paths)
