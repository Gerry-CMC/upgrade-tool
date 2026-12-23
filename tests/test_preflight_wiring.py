"""预检项的**声明 ↔ 接线**必须一一对应（2026-09-30 体检发现的一类病）。

:data:`~firmware_manager.core.preflight.checks.PREFLIGHT_ITEMS` 是文件头 §17.1
表的"声明式镜像"，而真正跑哪些检查由 ``PreflightEngine._upgrade_checks`` 里的
``_Fn(...)`` 决定。两者一旦漂移，会有两种后果：

* **声明了没接线**：表上写着"硬阻断"，实际一次都没跑。运维照着表以为有保护，
  其实没有 —— 2026-09-30 时 ``ssh_connect`` / ``auth`` / ``controller_index`` /
  ``tool_copy_sha256`` / ``permission`` 五项就是这个状态，而且**连实现都没有**
  （全仓找不到对应的 ``_check_*``）。
* **接线了没声明**：``_Fn.__init__`` 查不到名字时会把错误码兜底成
  ``ROLLBACK_PRECHECK_FAILED`` —— 于是 ``product_command`` 报出来的码
  （应为 ``PRODUCT_COMMAND_DRIFT``）被换成了回滚码，分级与文案全错。

判据取 **AST** 而不是 import：注释掉的条目天然不进 AST，正好符合本项目
"停用不删、注释保留"的惯例。
"""

from __future__ import annotations

import ast
from pathlib import Path

CHECKS = (
    Path(__file__).resolve().parents[1] / "firmware_manager" / "core" / "preflight" / "checks.py"
)


def _tree() -> ast.Module:
    return ast.parse(CHECKS.read_text(encoding="utf-8"))


def _declared_items(tree: ast.Module) -> set[str]:
    """``PREFLIGHT_ITEMS`` 里 ``PreflightItem("name", ...)`` 的第一个参数。"""
    names: set[str] = set()
    for node in tree.body:
        # ``PREFLIGHT_ITEMS: tuple[...] = (...)`` 是带注解的赋值（AnnAssign），
        # 不是普通 Assign —— 两种都要认，否则会解析出空集合、
        # 而"差集"断言恰好只看一侧，于是变成永远为真的假绿灯。
        if isinstance(node, ast.AnnAssign):
            target: ast.expr | None = node.target
        elif isinstance(node, ast.Assign):
            target = node.targets[0] if node.targets else None
        else:
            continue
        if not (isinstance(target, ast.Name) and target.id == "PREFLIGHT_ITEMS"):
            continue
        if node.value is None:  # pragma: no cover - 纯注解声明不会出现
            continue
        for element in ast.walk(node.value):
            if (
                isinstance(element, ast.Call)
                and isinstance(element.func, ast.Name)
                and element.func.id == "PreflightItem"
                and element.args
                and isinstance(element.args[0], ast.Constant)
            ):
                names.add(str(element.args[0].value))
    return names


def _wired_items(tree: ast.Module) -> set[str]:
    """``_upgrade_checks`` 里 ``_Fn("name", ...)`` 的第一个参数。"""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_upgrade_checks":
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Name)
                    and child.func.id == "_Fn"
                    and child.args
                    and isinstance(child.args[0], ast.Constant)
                ):
                    names.add(str(child.args[0].value))
    return names


def test_every_declared_preflight_item_is_actually_wired() -> None:
    """声明了就必须接线 —— 否则表在说谎（"以为有保护其实没有"）。"""
    tree = _tree()
    declared = _declared_items(tree)
    wired = _wired_items(tree)
    assert declared, "没解析出任何预检项（PREFLIGHT_ITEMS 改名了？）"

    unwired = declared - wired
    assert not unwired, (
        f"预检表里声明了 {sorted(unwired)}，但 _upgrade_checks 里没有接线 —— "
        "§17.1 表会让人以为这些门禁在生效。要么补实现并接线，"
        "要么按『停用不删』惯例注释掉声明并写明由谁负责。"
    )


def test_every_wired_preflight_item_is_declared() -> None:
    """接线了就必须声明 —— 否则 ``_Fn`` 会把它的错误码兜底成回滚码。"""
    tree = _tree()
    declared = _declared_items(tree)
    wired = _wired_items(tree)
    assert wired, "没解析出任何已接线的检查项（_upgrade_checks 改名了？）"

    undeclared = wired - declared
    assert not undeclared, (
        f"{sorted(undeclared)} 已经接线执行，却不在 PREFLIGHT_ITEMS 里 —— "
        "_Fn 查不到名字会把它的错误码兜底成 ROLLBACK_PRECHECK_FAILED，"
        "分级与用户看到的文案都会错（product_command 就是这样错过的）。"
    )
