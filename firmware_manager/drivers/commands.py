"""驱动子系统对目标机下发的**全部**命令字面量（§9 D1 —— 命令归代码，清单只声明数据）。

形状约定（与 ``adapters/base.py`` 同一口径）：

* 只读探测走 :data:`OS_RELEASE` / :data:`UNAME_ARCH` / :data:`UNAME_RELEASE` /
  :data:`PKG_MANAGER` / :data:`MODULE_VERSION` / :data:`MODULE_LOADED`；
* 安装命令由 :func:`render_install` 拼装 —— ``privilege`` 只来自
  ``SSHManager.privilege_prefix()``（固定 ``sudo -n``，缺 NOPASSWD 立即失败），
  ``package`` 一律经 :func:`shlex.quote`（远端路径来自主控生成的目录，仍要 quote：
  目录名含空格时未引号会被 shell 拆成两个词）；
* 参数逐字对齐参考项目 ``shuangzi-auto`` 的现场口径：
  ``rpm -Uvh --force --nodeps``（``-U`` 对未安装的包等同安装，fresh/upgrade 一条路）、
  ``dpkg -i``。

**启动盘 BDF 探测不在这里重复实现** —— 直接复用 ``adapters/base.py`` 那个模块常量
（同一对象；``tests/test_discovery_speed.py`` 有「全包只有一份实现」的 AST 护栏）。
"""

from __future__ import annotations

import shlex
from collections.abc import Iterable
from typing import Final

from ..adapters.base import _BOOT_DEVICE_BDFS_COMMAND

#: ``/etc/os-release`` 正文（``ID`` / ``VERSION_ID`` 由 ``osinfo.parse_os_release`` 解析）。
OS_RELEASE: Final[str] = "cat /etc/os-release"
UNAME_ARCH: Final[str] = "uname -m"
UNAME_RELEASE: Final[str] = "uname -r"

#: 包管理器探测：输出 ``rpm`` / ``deb`` / ``none`` 三态之一。
PKG_MANAGER: Final[str] = (
    "if command -v rpm >/dev/null 2>&1; then echo rpm; "
    "elif command -v dpkg >/dev/null 2>&1; then echo deb; "
    "else echo none; fi"
)

#: 已安装驱动（内核模块）版本：先按模块名问，模块还没进 ``modules.dep`` 时再按文件问。
MODULE_VERSION: Final[str] = (
    "modinfo -F version {module} 2>/dev/null | head -1; "
    "p=$(find /lib/modules/$(uname -r) -name '{module}.ko*' 2>/dev/null | head -1); "
    "[ -n \"$p\" ] && modinfo -F version \"$p\" 2>/dev/null | head -1"
)

#: 模块是否已加载（判定「已安装且生效」的必要条件之一）。
MODULE_LOADED: Final[str] = "lsmod | grep -w {module}"

#: 运行中内核模块的版本（``/sys/module/<m>/version``）；模块未加载时不存在该文件。
RUNNING_MODULE_VERSION: Final[str] = "cat /sys/module/{module}/version 2>/dev/null"

#: 包管理器安装记录查询（只回**已安装**的包名；未安装的候选包靠 stderr 重定向丢弃）。
#: ``rpm -q`` 多包查询里只要有一个未安装整体 rc 就是 1，但 stdout 仍列出已装包，解析端不看 rc。
PACKAGE_QUERY_RPM: Final[str] = "rpm -q --qf '%{NAME}\\n' {names} 2>/dev/null"
PACKAGE_QUERY_DEB: Final[str] = "dpkg-query -W -f='${Package} ${Status}\\n' {names} 2>/dev/null"
_PACKAGE_QUERIES: Final[dict[str, str]] = {"rpm": PACKAGE_QUERY_RPM, "deb": PACKAGE_QUERY_DEB}

#: 启动盘控制器 BDF（与 ``adapters/base.py`` 同一份实现）。
BOOT_DEVICE_BDFS: Final[str] = _BOOT_DEVICE_BDFS_COMMAND

INSTALL_RPM: Final[str] = "{privilege}rpm -Uvh --force --nodeps {package}"
INSTALL_DEB: Final[str] = "{privilege}dpkg -i {package}"

_TEMPLATES: Final[dict[str, str]] = {"rpm": INSTALL_RPM, "deb": INSTALL_DEB}

#: 安装后重启（**仅当用户显式开启「安装后重启」时才下发**：CLI ``--reboot`` /
#: GUI 勾选框）：``nohup`` + 哨兵 ``submitted`` —— ``shutdown`` 在部分发行版上会
#: 挂着不返回，走 ``run_detached`` 读到哨兵就收手，不让下发动作等到超时
#: （与固件 runner ``_issue_reboot`` 逐字同口径）。
REBOOT_SCRIPT: Final[str] = "nohup shutdown -r now >/dev/null 2>&1 & sleep 1; echo submitted"
REBOOT: Final[str] = "{privilege}bash -c {script}"


def _normalize_privilege(privilege: str) -> str:
    """提权前缀归一：``SSHManager.privilege_prefix()`` 返回 ``sudo -n``（**不带**尾随空格），
    而模板是 ``{privilege}rpm …`` / ``{privilege}bash …``。

    少那个分隔空格就拼成 ``sudo -nrpm -Uvh …``，sudo 把 ``-nrpm`` 当选项，实机报
    「未识别的选项 '--force'」+ usage（2026-12-25 现场踩过）。去首尾空白，非空时
    保证恰好一个尾随空格。
    """
    prefix = privilege.strip()
    return f"{prefix} " if prefix else ""


def render_install(fmt: str, *, privilege: str, package: str) -> str:
    """按包格式拼安装命令；未知格式抛 ``ValueError``（不猜）。

    ``privilege`` 只来自 ``SSHManager.privilege_prefix()``，归一化见
    :func:`_normalize_privilege`。
    """
    template = _TEMPLATES.get(fmt)
    if template is None:
        msg = f"未知的包格式：{fmt!r}（只支持 rpm / deb）"
        raise ValueError(msg)
    return template.format(privilege=_normalize_privilege(privilege), package=shlex.quote(package))


def render_reboot(privilege: str) -> str:
    """拼安装后重启命令：``<privilege>bash -c 'nohup shutdown -r now … & sleep 1; echo submitted'``。"""
    return REBOOT.format(
        privilege=_normalize_privilege(privilege), script=shlex.quote(REBOOT_SCRIPT)
    )


def render_module_version(module: str) -> str:
    return MODULE_VERSION.format(module=module)


def render_module_loaded(module: str) -> str:
    return MODULE_LOADED.format(module=module)


def render_running_module_version(module: str) -> str:
    return RUNNING_MODULE_VERSION.format(module=module)


def render_package_query(pkg_manager: str, package_names: Iterable[str]) -> str:
    """拼只读包查询命令；``names`` 已去重排序并逐个 ``shlex.quote``。空名单/未知格式抛 ValueError。"""
    template = _PACKAGE_QUERIES.get(pkg_manager)
    if template is None:
        msg = f"未知包管理器：{pkg_manager!r}（只支持 rpm / deb）"
        raise ValueError(msg)
    names = sorted({str(name).strip() for name in package_names if str(name).strip()})
    if not names:
        msg = "包名列表为空，无法查询包管理器"
        raise ValueError(msg)
    # 不能用 .format：查询格式串里自带 %{NAME} / ${Package} 花括号
    return template.replace("{names}", " ".join(shlex.quote(name) for name in names))


#: 目标机 PCI 设备表（只读）：每行 ``vvvv:dddd:svvv:sddd``（子系统读不到时该段为空）。
#: 产品卡匹配用 —— 与 ``driver.yaml`` 的 ``pci_ids`` 同一套写法（见 ``drivers/pci.py``）。
PCI_INVENTORY: Final[str] = (
    "for d in /sys/bus/pci/devices/*; do "
    'v=$(cat "$d/vendor" 2>/dev/null); dv=$(cat "$d/device" 2>/dev/null); '
    'sv=$(cat "$d/subsystem_vendor" 2>/dev/null); sd=$(cat "$d/subsystem_device" 2>/dev/null); '
    "printf '%s:%s:%s:%s\\n' \"${v#0x}\" \"${dv#0x}\" \"${sv#0x}\" \"${sd#0x}\"; done"
)
