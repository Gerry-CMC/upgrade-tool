"""工具口径：**每个 Adapter 恰好一个工具，且该工具必须在产品表里声明**（2026-09-27 用户口径）。

用户原话：

> 对于所有的产品类型配置文件中均会声明工具，**仅使用声明的工具**。

这句话有两个可机器校验的推论，本文件把它们钉成不变量：

1. **每个 Adapter 只有一个工具** —— 曾经 ``BroadcomHBAAdapter`` 声明了两个
   （``("sas4ircu", "storcli64")``）并按目标机实际装了的那个二选一，于是现场日志里
   冒出 ``sas4ircu``：**这个名字在 ``products.yaml`` 与任何 ``manifest.yaml`` 里都不存在**，
   用户只能理解为"配置写错了"（``JOB-20260927T060324``）。候选机制与 ``sas4ircu``
   命令集已于 2026-09-27 一并移除。
2. **Adapter 的工具必须出现在 ``config/products.yaml`` 的某个 ``tool:`` 里**，且
   ``(tool, device_type)`` 能解析回它自己。理由：``(tool, device_type)`` 就是"选哪个
   实现"的键（见 :func:`~firmware_manager.adapters.families.resolve_adapter_name`），
   所以"本类用什么工具"与"产品表声明了什么"本就是同一件事 —— 这条不变量一旦破了，
   就意味着有人给某个 Adapter 加了一个**没有型号在用**的工具（正是 ``sas4ircu`` 的处境）。

判据取自**真实**的注册表与**真实**的 ``config/products.yaml``，不是手抄的清单。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from firmware_manager.adapters.broadcom.hba import BroadcomHBAAdapter
from firmware_manager.adapters.families import FAMILIES, resolve_adapter_name
from firmware_manager.adapters.registry import ADAPTER_REGISTRY, ensure_adapters_loaded
from firmware_manager.catalog import load_catalog
from firmware_manager.config import Settings
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

_ROOT = Path(__file__).resolve().parents[1]
_PRODUCTS = _ROOT / "config" / "products.yaml"

#: 仿真适配器不参与真机发现，也不需要在产品表里登记（见 ``DiscoveryEngine`` 的
#: ``_SIMULATION_ADAPTERS``）—— 它是唯一豁免项。
_EXEMPT = frozenset({"MockAdapter"})


class _RecordingExecutor:
    """记录下发的每一条命令；``available`` 决定目标机上装了哪些工具。"""

    def __init__(self, *, available: tuple[str, ...] = ()) -> None:
        self.available = available
        self.commands: list[str] = []

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        hit = next((name for name in self.available if name in command), None)
        if "command -v" in command:
            output = f"/usr/local/bin/{hit}" if hit else "fwmanager-tool-missing"
        elif "test -x" in command:
            output = "fwmanager-tool-ok" if hit else "fwmanager-tool-missing"
        elif hit is None:
            output = ""
        elif "-v" in command:
            output = "CLI Version = 007.2203.0000.0000"
        else:
            output = ""
        return CommandResult(command=command, return_code=0, stdout=output, raw_stdout=output)


def _adapters() -> dict[str, Any]:
    ensure_adapters_loaded()
    return dict(ADAPTER_REGISTRY)


# ---------------------------------------------------------------------- #
# 1) 每个 Adapter 只有一个工具
# ---------------------------------------------------------------------- #
def test_every_adapter_declares_exactly_one_tool() -> None:
    """``tool_binaries()`` 恒为一个元素，且等于 ``tool_binary``。

    负向验证：把 ``DeviceAdapter.tool_binaries()`` 改回"候选列表"形态并给
    ``BroadcomHBAAdapter`` 加回 ``tool_candidates``，本用例对 HBA 一行立刻变红。
    """
    for name, cls in sorted(_adapters().items()):
        if name in _EXEMPT:  # 仿真 Adapter 的构造签名与真机 Adapter 不同，且不参与本策略
            continue
        adapter = cls(
            ssh=SimpleNamespace(),
            sftp=SimpleNamespace(),
            executor=_RecordingExecutor(),
            settings=Settings(),
        )
        assert adapter.tool_binaries() == (adapter.tool_binary,), (
            f"{name} 声明了多个工具或空工具：{adapter.tool_binaries()}"
        )


def test_hba_adapter_uses_storcli64_and_only_storcli64() -> None:
    """现场症状的反面：一台**两个工具都装着**的机器上，也只发 ``storcli64`` 命令。

    旧实现在这种机器上会挑走 ``sas4ircu``（候选顺序在前），于是日志里出现
    ``command -v sas4ircu`` / ``test -x …/sas4ircu``，而产品表那行
    ``storcli64 … ResetNow`` 会被判"不是本 Adapter 的工具"、静默退回内置模板。
    """
    executor = _RecordingExecutor(available=("sas4ircu", "storcli64"))
    adapter = BroadcomHBAAdapter(
        ssh=SimpleNamespace(), sftp=SimpleNamespace(), executor=executor, settings=Settings()
    )

    assert adapter.tool_binaries() == ("storcli64",)
    adapter.detect()

    foreign = [command for command in executor.commands if "sas4ircu" in command]
    assert foreign == [], f"声明只用 storcli64，却仍然动了别的工具：{foreign}"


# ---------------------------------------------------------------------- #
# 2) Adapter 的工具必须在产品表里声明（用户前提的机器校验版）
# ---------------------------------------------------------------------- #
def test_every_adapter_tool_is_declared_in_the_products_table() -> None:
    """每个 Adapter 的工具都要能对上 ``products.yaml`` 的某一行。

    这就是用户那句"所有的产品类型配置文件中均会声明工具"的机器校验版：
    一个 Adapter 若声明了一个**没有任何型号在用**的工具，它永远不会被选中
    （选实现靠 ``(tool, device_type)``），那份命令集就是死代码 —— ``sas4ircu``
    当初正是这种处境，却仍在日志里出现。
    """
    products = load_catalog(_PRODUCTS)
    declared = {
        (item.tool.strip(), item.device_type.strip().lower())
        for item in products
        if item.tool.strip()
    }

    missing: list[str] = []
    for name, cls in sorted(_adapters().items()):
        if name in _EXEMPT:
            continue
        tool = cls.tool_binary
        types = tuple(cls.supported_device_types)
        if not any((tool, kind) in declared for kind in types):
            missing.append(f"{name}（tool={cls.tool_binary!r}，types={types}）")

    assert not missing, (
        "这些 Adapter 的工具在 config/products.yaml 里没有任何型号在用：\n  "
        + "\n  ".join(missing)
        + "\n（要么给型号加一行，要么删掉这份命令集 —— 别让它继续出现在日志里）"
    )


def test_every_adapter_tool_resolves_back_to_that_adapter() -> None:
    """``(tool, device_type)`` 必须解析回**它自己** —— 否则计划选出的实现与实跑的不是一个。"""
    for name, cls in sorted(_adapters().items()):
        if name in _EXEMPT:
            continue
        for kind in cls.supported_device_types:
            assert resolve_adapter_name(cls.tool_binary, kind) == name, (
                f"{name} 的 ({cls.tool_binary!r}, {kind!r}) 解析到了别的实现"
            )


def test_every_declared_tool_has_an_adapter() -> None:
    """产品表里出现的每个工具都必须有实现（否则该型号扫不出来，且只在现场才暴露）。"""
    products = load_catalog(_PRODUCTS)
    unresolved = sorted(
        {
            f"{item.tool}（{item.device_type}，{item.model}）"
            for item in products
            if item.tool.strip() and not resolve_adapter_name(item.tool, item.device_type)
        }
    )
    assert not unresolved, f"这些产品表行没有对应实现：{unresolved}"


# ---------------------------------------------------------------------- #
# 3) 已移除的 ``sas4ircu`` 不许回来（除非真的有人声明它）
# ---------------------------------------------------------------------- #
def test_sas4ircu_has_no_family_and_no_adapter() -> None:
    """``sas4ircu`` 既不在工具家族表里，也不被任何 Adapter 使用。

    要重新支持老一代 SAS3 HBA（9300/9400），需要**同时**做三件事：
    ① 在 ``families.FAMILIES`` 加 ``("sas4ircu", "hba")``；
    ② 在 ``config/products.yaml`` 给具体型号加一行 ``tool: sas4ircu``；
    ③ 恢复该工具的命令集。
    只做③（就是这次被删掉的那份）等于"一个没人在用的工具仍然出现在日志里"。
    """
    assert ("sas4ircu", "hba") not in FAMILIES
    for name, cls in sorted(_adapters().items()):
        assert cls.tool_binary != "sas4ircu", f"{name} 又用回 sas4ircu 了"

    products = load_catalog(_PRODUCTS)
    assert not [item.model for item in products if item.tool.strip() == "sas4ircu"]


def test_no_adapter_source_mentions_a_second_tool_profile() -> None:
    """源码里不许再出现"工具名 → 命令集"的字典（多工具机制的形态）。

    走 AST 找**运行期字典**而不是文本包含：``hba.py`` 的注释里刻意留了
    ``sas4ircu`` 的历史说明（防止有人把候选机制加回来），文本匹配会把解释当实现。
    """
    import ast

    offenders: list[str] = []
    for path in sorted((_ROOT / "firmware_manager" / "adapters").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if not any("TOOL_PROFILES" in name for name in names):
                continue
            if isinstance(node.value, ast.Dict):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, f"又出现了多工具命令集字典：{offenders}"
