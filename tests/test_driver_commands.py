"""``drivers/commands.py``：命令字面量的归属与形状（§9 D1 —— 命令只在代码里）。

钉住四件事：

1. 安装命令的可执行名与 ``package.format`` 一一对应（rpm / dpkg）；
2. 安装参数逐字为参考项目（``shuangzi-auto``）的现场口径：
   ``rpm -Uvh --force --nodeps`` / ``dpkg -i``；
3. 占位符只有 ``{privilege}`` / ``{package}`` / ``{module}``；
4. 启动盘 BDF 探测**只有一份实现** —— 与 ``adapters.base`` 里那个是同一个对象。
"""

from __future__ import annotations

import pytest

from firmware_manager.adapters import base as adapters_base
from firmware_manager.drivers import commands


def test_rpm_install_command_shape() -> None:
    rendered = commands.render_install("rpm", privilege="sudo -n ", package="/tmp/d/x.rpm")
    assert rendered == "sudo -n rpm -Uvh --force --nodeps /tmp/d/x.rpm"


def test_deb_install_command_shape() -> None:
    rendered = commands.render_install("deb", privilege="", package="/tmp/d/x.deb")
    assert rendered == "dpkg -i /tmp/d/x.deb"


def test_install_rejects_unknown_format() -> None:
    with pytest.raises(ValueError):
        commands.render_install("msi", privilege="", package="/tmp/d/x.msi")


def test_package_path_is_shell_quoted() -> None:
    rendered = commands.render_install("rpm", privilege="", package="/tmp/d/a b;rm -rf /.rpm")
    assert rendered == "rpm -Uvh --force --nodeps '/tmp/d/a b;rm -rf /.rpm'"


def test_module_commands_carry_the_placeholder() -> None:
    assert "{module}" in commands.MODULE_VERSION
    assert "{module}" in commands.MODULE_LOADED
    assert "modinfo" in commands.MODULE_VERSION
    assert "lsmod" in commands.MODULE_LOADED


def test_boot_device_bdfs_is_the_single_existing_implementation() -> None:
    """与 ``adapters/base.py`` 是**同一个对象** —— 不许复制第二份 shell（有 AST 护栏看着）。"""
    assert commands.BOOT_DEVICE_BDFS == adapters_base._BOOT_DEVICE_BDFS_COMMAND
    assert commands.BOOT_DEVICE_BDFS is adapters_base._BOOT_DEVICE_BDFS_COMMAND


def test_pkg_manager_probe_mentions_both_managers() -> None:
    assert "rpm" in commands.PKG_MANAGER and "dpkg" in commands.PKG_MANAGER
    assert "echo none" in commands.PKG_MANAGER


def test_pci_inventory_is_sysfs_only_read_only() -> None:
    cmd = commands.PCI_INVENTORY
    assert "/sys/bus/pci/devices" in cmd
    for verb in ("rm ", "dd ", "mkfs", "rpm ", "dpkg ", "> /"):
        assert verb not in cmd


def test_privilege_prefix_without_trailing_space_gets_one() -> None:
    """实机 bug：``SSHManager.privilege_prefix()`` 返回 ``sudo -n``（**无**尾随空格），
    直接喂模板会拼出 ``sudo -nrpm -Uvh …`` → sudo 把 ``-nrpm`` 当选项，报
    「未识别的选项 '--force'」+ usage，安装必失败。渲染端必须自己补这一个空格。
    """
    rendered = commands.render_install("rpm", privilege="sudo -n", package="/tmp/d/x.rpm")
    assert rendered == "sudo -n rpm -Uvh --force --nodeps /tmp/d/x.rpm"
    debr = commands.render_install("deb", privilege="sudo -n", package="/tmp/d/x.deb")
    assert debr == "sudo -n dpkg -i /tmp/d/x.deb"


def test_privilege_prefix_whitespace_is_normalized() -> None:
    assert (
        commands.render_install("rpm", privilege="  sudo -n  ", package="/tmp/d/x.rpm")
        == "sudo -n rpm -Uvh --force --nodeps /tmp/d/x.rpm"
    )
    assert (
        commands.render_install("rpm", privilege="   ", package="/tmp/d/x.rpm")
        == "rpm -Uvh --force --nodeps /tmp/d/x.rpm"
    )
