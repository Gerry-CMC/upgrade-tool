"""CLI 的 ``--reboot/--no-reboot``：把重启选择**写进计划条目**。

执行期的重启口径只有一个来源 —— 计划条目上的 ``reboot_after_upgrade``
（见 ``tests/test_reboot_flag_single_source.py``）。GUI 是在"第 2 步"的表格里
逐产品盖章；CLI 没有那张表，所以必须由这个开关显式给出，否则
"没盖章 = 不重启"会让需要重启激活的固件永远激活不了。

盖章动作收敛在 :func:`stamp_reboot_choice` 一处：``plan``（落盘计划）与
``upgrade``（不传 ``--plan`` 时的临时计划）**两条路都必须盖** ——
漏一条，那条路上的"需重启才生效"就永远不生效，而症状要到刷写窗口才暴露。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from click.testing import CliRunner

from firmware_manager.cli import plan as plan_module
from firmware_manager.cli import upgrade as upgrade_module
from firmware_manager.cli.builders import stamp_reboot_choice
from firmware_manager.cli.main import cli
from firmware_manager.constants import PlanAction
from firmware_manager.core.models.plan import UpgradePlanEntry

pytestmark = pytest.mark.failure_scenario


def _entry(device_id: str, *, current: bool | None = None) -> UpgradePlanEntry:
    return UpgradePlanEntry(
        host_id="srv-001",
        device_id=device_id,
        pci_address="0000:41:00.0",
        current_version="1.0",
        target_version="2.0",
        firmware_id="firmware-x",
        firmware_sha256="a" * 64,
        action=PlanAction.UPGRADE,
        reboot_after_upgrade=current,
    )


@pytest.mark.parametrize("choice", [True, False])
def test_stamp_overwrites_every_entry(choice: bool) -> None:
    """**无条件**覆盖每条条目：``None``（老计划）、``True``、``False`` 三种现状都要盖。

    "只盖 ``None`` 的那些"是很容易顺手写出来的实现，但它会让"选是"盖不动已经
    盖过 ``False`` 的条目 —— 与 ``None`` 回落到 Manifest 是同一类错法（计划说了不算）。
    故这里三种现状各来一条，断言结果**全部**等于本次选择。
    负向验证：把实现改成 ``if entry.reboot_after_upgrade is None`` 那种写法，本用例变红。
    """
    stamped = stamp_reboot_choice(
        [_entry("d-none"), _entry("d-true", current=True), _entry("d-false", current=False)],
        reboot_after=choice,
    )

    assert [entry.reboot_after_upgrade for entry in stamped] == [choice, choice, choice]


def test_stamp_does_not_mutate_the_input() -> None:
    """模型是不可变的：盖章必须返回新对象（``model_copy``），不能就地改。"""
    original = _entry("d1")

    stamped = stamp_reboot_choice([original], reboot_after=True)

    assert original.reboot_after_upgrade is None
    assert stamped[0] is not original


def test_stamp_handles_an_empty_plan() -> None:
    """计划里没有 UPGRADE 条目时返回空列表，不抛异常。"""
    assert stamp_reboot_choice([], reboot_after=True) == []


# ---------------------------------------------------------------------- #
# 两个命令都必须暴露这个开关、并且都用同一个盖章实现
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("command", ["plan", "upgrade"])
def test_both_commands_expose_the_reboot_switch(command: str) -> None:
    """``--reboot/--no-reboot`` 在两条命令上都得有（缺一条 = 那条路永远不重启）。"""
    result = CliRunner().invoke(cli, [command, "--help"])

    assert result.exit_code == 0, result.output
    assert "--reboot" in result.output and "--no-reboot" in result.output, result.output


def _calls_stamp(module) -> bool:
    """模块里有没有 ``stamp_reboot_choice(...)`` 的调用（AST，比字符串匹配可靠）。"""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name == "stamp_reboot_choice":
            return True
    return False


@pytest.mark.parametrize(
    "module",
    [plan_module, upgrade_module],
    ids=["cli/plan.py", "cli/upgrade.py"],
)
def test_both_commands_use_the_shared_stamp(module) -> None:
    """两条命令都调用共享盖章函数 —— 防止有人在其中一条里自己写一遍（然后漏掉）。

    负向验证：把 ``cli/plan.py`` 里的调用换成内联 ``model_copy``，本用例对该行变红。
    """
    assert _calls_stamp(module), f"{module.__name__} 没有调用 stamp_reboot_choice"
