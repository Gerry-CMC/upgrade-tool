"""结构棘轮：超长文件与 God class 只许缩、不许长。

背景与拆分顺序见 docs/复杂度欠账.md。

这不是代码质量评分，只是一个客观、可自动判定的防回退闸门：没有它，
gui/main.py 从 5200 行长到 6350 行都不会有人发现。

规则：

1. 每个源文件默认不超过 MAX_FILE_LINES 行、每个类默认不超过
   MAX_CLASS_METHODS 个方法；
2. 2026-10-28 已经超标的，把当前值冻结在下面两张表里 —— 只允许变小；
3. 一旦某个文件或类缩回预算以内，必须从表里删掉那一项，否则它还能再长回
   冻结值（见 test_registry_only_lists_real_offenders）。

要抬预算，先在 docs/复杂度欠账.md 写清理由，再改这里的数字。
"""

from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SCAN_DIRS = ("firmware_manager", "gui")

MAX_FILE_LINES = 1000

MAX_CLASS_METHODS = 40

# 2026-10-28 冻结的既成债务：{相对路径: 当日行数}。
# 2026-10-29：``core/orchestrator.py`` 已随执行调度改造（批次循环 →
# core/executor/pipeline.py 主机独立流水）回落到 1000 行以内（实测 825 行），
# 按 test_registry_only_lists_real_offenders 规则从冻结表删除该条目。
# 2026-10-29：`firmware_manager/catalog.py` 与 `gui/wizard.py` 因客户版配置封存
# （配置表「明文 → .enc → 内置载荷」三级读取与「只顶替本程序自己的表」规则，以及界面
# 按客户口径收敛「检查固件仓库」的输出）各增数十行，冻结值随之上调。两处都是**新能力
# 只能落在这里** —— catalog 是配置表读写的唯一归属地，wizard 是那个只读对话框的唯一
# 归属地（脱敏辅助函数已按分层规则下沉到 `firmware_manager/product_scope.py`，
# 没有把业务逻辑留在界面层）。
_FILE_BUDGET: dict[str, int] = {
    "firmware_manager/adapters/base.py": 1253,
    "firmware_manager/adapters/broadcom/hba.py": 1017,
    "firmware_manager/adapters/broadcom/raid.py": 1082,
    "firmware_manager/adapters/linkdata/raid.py": 1086,
    "firmware_manager/capacity.py": 1194,
    "firmware_manager/catalog.py": 1624,
    "firmware_manager/constants.py": 1121,
    "firmware_manager/core/discovery/engine.py": 1453,
    "firmware_manager/core/executor/runner.py": 4486,
    "firmware_manager/core/planner/planner.py": 1102,
    "firmware_manager/core/preflight/checks.py": 1634,
    "firmware_manager/database/repository.py": 1272,
    "gui/build.py": 1794,
    "gui/main.py": 6349,
    "gui/refresh.py": 1853,
    "gui/wizard.py": 2598,
}

# 2026-10-28 冻结的 God class：{"路径::类名": 当日方法数}。
_CLASS_BUDGET: dict[str, int] = {
    "firmware_manager/adapters/base.py::DeviceAdapter": 50,
    "firmware_manager/core/executor/runner.py::TaskRunner": 109,
    "gui/main.py::MainWindow": 226,
    "gui/refresh.py::RefreshMixin": 51,
}


def _source_files() -> list[Path]:
    found: list[Path] = []
    for name in _SCAN_DIRS:
        found.extend(sorted((_ROOT / name).rglob("*.py")))
    return found


def _rel(path: Path) -> str:
    return path.relative_to(_ROOT).as_posix()


def _method_count(node: ast.ClassDef) -> int:
    return sum(
        1
        for item in node.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
    )


def test_no_source_file_exceeds_its_budget() -> None:
    """超过预算即失败；已冻结的债务不许再涨。"""
    offenders: list[str] = []
    for path in _source_files():
        rel = _rel(path)
        lines = len(path.read_text(encoding="utf-8").splitlines())
        limit = _FILE_BUDGET.get(rel, MAX_FILE_LINES)
        if lines > limit:
            offenders.append(f"{rel}: {lines} 行 > 上限 {limit}（多 {lines - limit} 行）")
    assert not offenders, (
        "以下文件超过行数预算。请拆分，或在 docs/复杂度欠账.md 写明理由后抬预算:\n"
        + "\n".join(offenders)
    )


def test_no_class_exceeds_its_method_budget() -> None:
    """God class 不许继续变大。"""
    offenders: list[str] = []
    for path in _source_files():
        rel = _rel(path)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            key = f"{rel}::{node.name}"
            count = _method_count(node)
            limit = _CLASS_BUDGET.get(key, MAX_CLASS_METHODS)
            if count > limit:
                offenders.append(f"{key}: {count} 个方法 > 上限 {limit}")
    assert not offenders, (
        "以下类超过方法数预算。请拆分，或在 docs/复杂度欠账.md 写明理由后抬预算:\n"
        + "\n".join(offenders)
    )


def test_registry_has_no_stale_entries() -> None:
    """豁免表里不许留下已不存在的路径（改名或删除后要同步）。"""
    stale = [k for k in _FILE_BUDGET if not (_ROOT / k).is_file()]
    stale += [k for k in _CLASS_BUDGET if not (_ROOT / k.split("::")[0]).is_file()]
    assert not stale, "豁免表里有已不存在的路径：" + ", ".join(stale)


def test_registry_only_lists_real_offenders() -> None:
    """棘轮的牙齿：缩回预算内就必须把豁免删掉。

    否则一份曾经 6350 行的豁免会永久允许它涨回 6350 行 —— 那就不是棘轮了。
    """
    stale: list[str] = []
    for rel, frozen in _FILE_BUDGET.items():
        path = _ROOT / rel
        if path.is_file() and len(path.read_text(encoding="utf-8").splitlines()) <= MAX_FILE_LINES:
            stale.append(f"{rel} 已回落到 {MAX_FILE_LINES} 行以内，请从 _FILE_BUDGET 删除（冻结值 {frozen}）")
    for key, frozen in _CLASS_BUDGET.items():
        rel, _, cls_name = key.partition("::")
        path = _ROOT / rel
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if (
                isinstance(node, ast.ClassDef)
                and node.name == cls_name
                and _method_count(node) <= MAX_CLASS_METHODS
            ):
                stale.append(f"{key} 已回落到 {MAX_CLASS_METHODS} 个方法以内，请从 _CLASS_BUDGET 删除（冻结值 {frozen}）")
    assert not stale, "\n".join(stale)

